"""Tests for the diary LLM-extraction windowing in diary_manager.py.

Covers both extractors that read a diary entry: person *names* and search
*keywords*. They had the same defect in the same shape -- a prefix slice --
and were fixed the same way, so they are guarded together here.

diary_manager cannot be imported without the DB drivers, so the function under
test is lifted out of the source with ``ast.get_source_segment`` and exec'd
against stubs — the same technique test_embedding_reliability.py uses, and the
same reason: it tests the shipping code rather than a transcription of it.

The defect these guard against was silent. The old code sent ``content[:2000]``
to the extractor, so on a long entry every person named after character 2000
was simply never linked. Nothing errored, and the only visible symptom was a
missing MENTIONS edge that nobody was looking for.
"""

import ast
import asyncio
import datetime
import json
import os
import re
import sys
import types
import typing
import unittest
from typing import Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from chunking import normalize_text
from matching_utils import parse_people_name_array, plan_search_scope, text_windows
from prompts import load_prompt

MCP_TOOLS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src/mem_mcp/api/mcp_tools.py")
DIARY_MANAGER = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src/mem_mcp/domain/diary_manager.py")


def _segment(name):
    """The source of one top-level function in diary_manager.py."""
    with open(DIARY_MANAGER, "r", encoding="utf-8") as handle:
        source = handle.read()
    tree = ast.parse(source)
    target = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name
    )
    return source, tree, target, ast.get_source_segment(source, target)


class _Recorder:
    """Collects everything the lifted code would have logged."""

    def __init__(self):
        self.warnings = []
        self.debugs = []

    def warning(self, message, *a, **k):
        self.warnings.append(str(message))

    def debug(self, message, *a, **k):
        self.debugs.append(str(message))

    def __getattr__(self, _name):  # info/error/... must not explode
        return lambda *a, **k: None


def _lift(name, **overrides):
    """Exec one top-level function out of diary_manager.py with stubs."""
    _source, _tree, _target, segment = _segment(name)
    namespace = {"normalize_text": normalize_text, "os": os, "re": re, "json": json,
                 # Phase 3: the read paths consult the sharing policy; stub it
                 # off exactly as production is off by default, so lifted
                 # behaviour tests keep driving the pre-sharing shape.
                 "sharing": types.SimpleNamespace(
                     accessible_owner_scope=lambda uid: None,
                     readable_owner_ids=lambda uid: None,
                     record_visible=lambda *a, **k: True,
                     record_visible_related=lambda *a, **k: True,
                     # Sharing off: nothing is read-only, so a lifted read path
                     # emits no readOnly key and the pre-sharing row shape holds.
                     record_read_only=lambda *a, **k: False,
                     primary_scope_hidden=lambda *a, **k: False,
                 )}
    namespace.update(overrides)
    exec(segment, namespace)  # noqa: S102 - executing our own source
    return namespace[name]


def _lift_keyword_extractor(llm, recorder=None, **overrides):
    """Lift ``extract_diary_keywords`` with everything it touches in scope.

    Behavioural rather than source-level on purpose. The defect it replaced was
    a slice, and a slice is invisible to a call-count assertion: the old code
    also made exactly one call, it just sent a different argument. Only a test
    that inspects what was actually sent can tell the two apart.
    """
    recorder = recorder or _Recorder()
    clean = _lift("_clean_keywords")
    namespace = {
        "text_windows": text_windows,
        "KEYWORD_EXTRACT_WINDOW": 6000,
        "KEYWORD_EXTRACT_OVERLAP": 600,
        "KEYWORD_EXTRACT_WARN_WINDOWS": 6,
        "KEYWORD_LIMIT": 20,
        "logger": recorder,
        "get_llm_response": llm,
        "_clean_keywords": clean,
        "_EXTRACT_PREAMBLE": "stub system prompt",
        # The function passes this explicitly now that extraction has its own
        # model. The stub LLM asserts on `model`, so a NameError here would be
        # indistinguishable from a broken extractor.
        "TINY_MODEL": "stub-extract-model",
        "TINY_LLM_URL": "http://test-ollama",
        "re": re,
        "json": json,
        # The window loop now delegates each window to the shared per-window
        # helper, which is lifted with the same stub LLM so the assertions on
        # what was sent still inspect the actual request.
        "_extract_keywords_for_window": _lift(
            "_extract_keywords_for_window",
            get_llm_response=llm,
            _EXTRACT_PREAMBLE="stub system prompt",
            _KEYWORD_EXTRACT_TASK="stub task instruction",
            KEYWORD_JSON_SCHEMA={"type": "object"},
            _clean_keywords=clean,
            TINY_MODEL="stub-extract-model",
            TINY_LLM_URL="http://test-ollama",
            logger=recorder,
        ),
    }
    namespace.update(overrides)
    return _lift("extract_diary_keywords", **namespace)


class PeopleWindowTests(unittest.TestCase):
    def setUp(self):
        self.windows = _lift(
            "people_extract_windows",
            PEOPLE_EXTRACT_WINDOW=6000,
            PEOPLE_EXTRACT_OVERLAP=600,
        )

    def test_blank_content_yields_no_calls(self):
        self.assertEqual(self.windows(""), [])
        self.assertEqual(self.windows("   \n\t "), [])
        self.assertEqual(self.windows(None), [])

    def test_window_count_at_and_just_past_the_boundary(self):
        # One fact, three inputs: how many calls an entry of a given length
        # costs, and what those windows contain. Each case carries its own
        # expected window list, so "a short entry" and "exactly at the window"
        # cannot be satisfied by the same answer.
        cases = (
            ("short entry", "Alice called Bob.", ["Alice called Bob."]),
            ("exactly at the window", "x" * 6000, ["x" * 6000]),
            ("one char past the window", "x" * 6001, ["x" * 6000, "x" * 601]),
        )
        for label, content, expected in cases:
            with self.subTest(label):
                self.assertEqual(self.windows(content), expected)

    def test_every_character_is_seen_by_some_window(self):
        """The defect: content past the first window was never looked at.

        Asserted by walking the source offsets rather than by searching for
        substrings — a name-shaped needle would match at every offset in
        repetitive text, which is how a coverage test can pass while the code
        skips the middle.
        """
        body = "".join(f"{i:06d}" for i in range(6000))
        windows = self.windows(body)
        self.assertGreater(len(windows), 1, "36k chars must not be one window")
        covered = [False] * len(body)
        offset = 0
        for window in windows:
            # Each window is a slice of the body. The body is non-repetitive so
            # index() lands on the true offset rather than an earlier match.
            index = body.index(window, max(0, offset - 700))
            for pos in range(index, index + len(window)):
                covered[pos] = True
            offset = index
        self.assertTrue(all(covered), "some characters were in no window")

    def test_windows_overlap_so_a_name_is_not_cut_in_half(self):
        window, overlap = 1000, 200
        windows = _lift(
            "people_extract_windows",
            PEOPLE_EXTRACT_WINDOW=window,
            PEOPLE_EXTRACT_OVERLAP=overlap,
        )("x" * 2500)
        self.assertGreater(len(windows), 1)
        for earlier, later in zip(windows, windows[1:]):
            self.assertTrue(
                earlier.endswith(later[:overlap]),
                "consecutive windows must share a boundary region",
            )

    def test_a_name_across_a_boundary_lands_whole_in_at_least_one_window(self):
        window, overlap = 500, 100
        body = ("filler " * 200) + "ALICE SMITH" + (" filler" * 200)
        windows = _lift(
            "people_extract_windows",
            PEOPLE_EXTRACT_WINDOW=window,
            PEOPLE_EXTRACT_OVERLAP=overlap,
        )(body)
        self.assertTrue(
            any("ALICE SMITH" in w for w in windows),
            "the name was split across every window boundary",
        )

    def test_crlf_is_normalised(self):
        self.assertEqual(self.windows("a\r\nb"), ["a\nb"])

    def test_explicit_overrides_win_over_the_module_constants(self):
        windows = _lift(
            "people_extract_windows",
            PEOPLE_EXTRACT_WINDOW=6000,
            PEOPLE_EXTRACT_OVERLAP=600,
        )("y" * 500, window=100, overlap=10)
        # step = 100 - 10 = 90, so range(0, 500, 90) yields 6 windows.
        self.assertEqual(len(windows), len(range(0, 500, 90)))
        self.assertTrue(all(len(w) <= 100 for w in windows))

    def test_overlap_cannot_reach_the_window_size(self):
        """A degenerate overlap would make the step zero and never terminate."""
        windows = _lift(
            "people_extract_windows",
            PEOPLE_EXTRACT_WINDOW=100,
            PEOPLE_EXTRACT_OVERLAP=100,
        )("z" * 1000)
        self.assertGreater(len(windows), 1)
        self.assertTrue(all(w for w in windows))

    def test_configured_constants_read_the_environment(self):
        # Scoped to the assignment statement, not the whole file: `assertIn("6000",
        # source)` over 2500 lines of diary_manager passes on any 6000 anywhere,
        # so it could not tell this constant's default from a neighbour's. The
        # statement is found by AST so the default and the clamp are checked on
        # the same line that binds the name.
        with open(DIARY_MANAGER, "r", encoding="utf-8") as handle:
            source = handle.read()
        tree = ast.parse(source)
        for name, default in (
            ("PEOPLE_EXTRACT_WINDOW", "6000"),
            ("PEOPLE_EXTRACT_OVERLAP", "600"),
        ):
            with self.subTest(constant=name):
                target = next(
                    node for node in tree.body
                    if isinstance(node, ast.Assign)
                    and any(isinstance(t, ast.Name) and t.id == name
                            for t in node.targets)
                )
                stmt = ast.get_source_segment(source, target)
                self.assertTrue(stmt.startswith(f"{name} = max("),
                                msg=f"{name} must be clamped at the lower bound, got: {stmt}")
                self.assertIn(f'"{default}"', stmt,
                              msg=f"{name} must default to {default}, got: {stmt}")


class ExtractLoopTests(unittest.TestCase):
    """The caller must union every window rather than keep the last result."""

    def setUp(self):
        with open(DIARY_MANAGER, "r", encoding="utf-8") as handle:
            self.source = handle.read()
        tree = ast.parse(self.source)
        self.fn = next(
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "_extract_people_names"
        )
        self.body = ast.get_source_segment(self.source, self.fn)

    def test_it_loops_over_windows(self):
        self.assertIn("for index, window in enumerate(windows):", self.body)
        # The guard moved into the shared per-window helper; the loop's own
        # responsibility is to route each window through it with the window as
        # the prompt.
        self.assertIn("_extract_names_for_window(", self.body)
        self.assertIn(
            "_extract_names_for_window(window", self.body,
            msg="the window must be the prompt the guarded helper is handed",
        )

    def test_it_no_longer_slices_the_content_to_2000_chars(self):
        self.assertFalse(
            "content[:2000]" in self.body, "the silent 2000-char truncation is back"
        )
        # The literal check above is one spelling of the defect; the AST walk is
        # the rule. `assertNotIn("content[:2000]", body)` alone passes on a
        # rewrite to `body[:2000]`, which is the same truncation under another
        # name -- and a substring guard is also what a docstring quoting the
        # slice trips, so neither half is sufficient alone.
        for node in ast.walk(ast.parse(self.body)):
            if not isinstance(node, ast.Slice) or node.lower is not None:
                continue
            upper = node.upper
            if isinstance(upper, ast.Constant) and isinstance(upper.value, int):
                self.fail(f"a numeric prefix slice is back in _extract_people_names: "
                          f"{ast.get_source_segment(self.body, node)}")

    def test_one_failing_window_does_not_discard_the_others(self):
        """The loop needs a try inside the loop, not around the whole thing."""
        loop_start = self.body.index("for index, window in enumerate(windows):")
        loop_body = self.body[loop_start:]
        self.assertIn("except Exception", loop_body)
        # ...and the except must be inside the for, i.e. the accumulate line
        # has to precede the handler in the same block.
        self.assertLess(
            loop_body.index("found.extend"),
            loop_body.index("except Exception"),
            "accumulation must happen inside the try",
        )

    def test_results_are_deduped_across_windows(self):
        self.assertIn("clean_extracted_people_names(found)", self.body)

    def test_a_very_long_entry_warns_instead_of_truncating(self):
        """A cap would silently drop the tail — the exact bug being fixed."""
        self.assertIn("PEOPLE_EXTRACT_WARN_WINDOWS", self.body)
        self.assertIn("logger.warning", self.body)
        self.assertNotRegex(
            self.body, r"windows\[:\s*\d+\s*\]", "windows must not be sliced to a cap"
        )

    def test_the_old_whole_entry_debug_line_records_the_window_count(self):
        self.assertRegex(self.body, r"windows=\{len\(windows\)\}")


# ---------------------------------------------------------------------------
# The extraction call site
# ---------------------------------------------------------------------------
class PeopleExtractionCallSiteTests(unittest.TestCase):
    """The extractor must use the decode guard, not the bare chat call.

    ``get_extraction_response`` is covered behaviourally in
    ``test_llm_reliability``, and on its own that is not enough: the defect it
    exists for is a *wrong call site*. Reverting `_extract_people_names` to
    `get_llm_response` restores the greedy decode that looped and leaves every
    guard test green — the same lesson as `OllamaModelMatchTests`.
    """

    def _runner(self, llm, recorder=None):
        recorder = recorder or _Recorder()

        def dedupe_names(names):
            # `clean_extracted_people_names` is imported from common rather than
            # defined in diary_manager, so there is no source here to lift. The
            # stub keeps the property these tests rely on and nothing else.
            seen = set()
            out = []
            for name in names or []:
                if not isinstance(name, str):
                    continue
                key = name.strip().lower()
                if key and key not in seen:
                    seen.add(key)
                    out.append(name.strip())
            return out

        namespace = {
            "logger": recorder,
            # The lifted windowing helper resolves its own module constants, so
            # they have to travel with it — a NameError here is indistinguishable
            # from a broken extractor.
            "people_extract_windows": _lift(
                "people_extract_windows",
                PEOPLE_EXTRACT_WINDOW=6000,
                PEOPLE_EXTRACT_OVERLAP=600,
            ),
            "PEOPLE_EXTRACT_WINDOW": 6000,
            "PEOPLE_EXTRACT_OVERLAP": 600,
            "PEOPLE_EXTRACT_WARN_WINDOWS": 6,
            "PEOPLE_EXTRACT_MAX_TOKENS": 800,
            "_EXTRACT_PREAMBLE": "stub system prompt",
            "TINY_MODEL": "stub-extract-model",
            "TINY_LLM_URL": "http://test-ollama",
            "clean_extracted_people_names": dedupe_names,
            "parse_people_name_array": parse_people_name_array,
            "get_extraction_response": llm,
            # The loop now delegates each window to the shared per-window
            # helper, lifted with the same stub guard so the assertions on what
            # was sent still inspect the actual request.
            "_extract_names_for_window": _lift(
                "_extract_names_for_window",
                get_extraction_response=llm,
                _EXTRACT_PREAMBLE="stub system prompt",
                _PEOPLE_EXTRACT_TASK="stub task instruction",
                PEOPLE_JSON_SCHEMA={"type": "array"},
                TINY_MODEL="stub-extract-model",
            TINY_LLM_URL="http://test-ollama",
                PEOPLE_EXTRACT_MAX_TOKENS=800,
                parse_people_name_array=parse_people_name_array,
                clean_extracted_people_names=dedupe_names,
                logger=recorder,
            ),
        }
        return _lift("_extract_people_names", **namespace), recorder

    def test_the_extractor_calls_the_guarded_helper_not_the_bare_chat_call(self):
        """Two halves, because the guard moved into the shared per-window
        helper: the names loop must go through that helper (a test of the
        helper is not a test of its call site), and the helper must go through
        the decode guard."""
        _source, _tree, _target, segment = _segment("_extract_people_names")
        self.assertIn("_extract_names_for_window(", segment)
        self.assertNotIn("get_llm_response(", segment,
                         msg="the bare chat call is the greedy decode that looped")
        _src2, _tree2, _target2, helper = _segment("_extract_names_for_window")
        self.assertIn("get_extraction_response(", helper)
        self.assertNotIn("get_llm_response(", helper,
                         msg="the bare chat call is the greedy decode that looped")

    def test_the_guard_gets_the_window_label_and_the_extraction_model(self):
        calls = []

        async def llm(prompt, **kw):
            calls.append((prompt, kw))
            return '["Anna Weber"]'

        runner, _rec = self._runner(llm)
        names = asyncio.run(runner("## Participants\nAnna Weber"))
        self.assertEqual(names, ["Anna Weber"])
        self.assertEqual(len(calls), 1)
        _prompt, kw = calls[0]
        self.assertEqual(kw["model"], "stub-extract-model")
        self.assertIn("window 1/1", kw["label"])
        # MEM_PEOPLE_EXTRACT_TOKENS bounds the answer, and an unbounded answer
        # is how a loop runs to `done_reason: length` instead of being caught.
        self.assertEqual(kw["num_predict"], 800)

    def test_the_guard_is_told_what_a_usable_answer_looks_like(self):
        """A genuine `[]` is an answer; `" A A A A"` is not. The predicate is
        what tells the helper apart those two, so it has to be handed over."""
        captured = {}

        async def llm(prompt, **kw):
            captured["is_good"] = kw.get("is_good")
            return "[]"

        runner, _rec = self._runner(llm)
        self.assertEqual(asyncio.run(runner("some text")), [])
        is_good = captured.get("is_good")
        self.assertTrue(callable(is_good), msg="the helper cannot classify anything without it")
        self.assertTrue(is_good("[]"), msg="no people in this window is a real answer")
        self.assertTrue(is_good('["Anna Weber"]'))
        self.assertFalse(is_good(" A" * 40), msg="the production degeneration must be rejected")

    def test_one_failed_window_is_logged_at_warning_and_the_others_survive(self):
        """The log line is the fix for the report: production runs at WARNING,
        so a DEBUG line here is why `A A A` looked like a model that found no
        names."""
        calls = []

        async def llm(prompt, **kw):
            calls.append(prompt)
            if len(calls) == 1:
                raise RuntimeError("prediction aborted, token repeat limit reached")
            return '["Tom Berg"]'

        long_text = "x" * 6000 + "\n## Participants\nTom Berg"
        runner, rec = self._runner(llm)
        names = asyncio.run(runner(long_text))
        self.assertEqual(names, ["Tom Berg"],
                         msg="one bad window must not discard the other windows")
        self.assertTrue(
            any("window 1/2" in w and "failed" in w for w in rec.warnings),
            msg=f"the failure was not logged at WARNING: {rec.warnings}",
        )

    def test_an_unparseable_answer_is_reported_rather_than_swallowed(self):
        async def llm(prompt, **kw):
            return " A" * 40

        runner, rec = self._runner(llm)
        self.assertEqual(asyncio.run(runner("Anna Weber and Tom Berg")), [])
        self.assertTrue(
            any("no JSON array" in w for w in rec.warnings),
            msg=f"an answer that parsed to nothing must say so: {rec.warnings}",
        )

    def test_the_resolver_hop_is_guarded_too(self):
        """The binder is the second LLM call per window, and it had the same
        greedy decode. It must be the callable handed to the resolver, not
        `get_llm_response`."""
        _source, _tree, _target, segment = _segment("_auto_link_people")
        self.assertIn("_bind_people_llm", segment)
        _src2, _tree2, _target2, binder = _segment("_bind_people_llm")
        self.assertIn("get_extraction_response(", binder)
        self.assertNotIn("get_llm_response(", binder)


# ---------------------------------------------------------------------------
# Diary keyword extraction
# ---------------------------------------------------------------------------
class KeywordCleanTests(unittest.TestCase):
    """The dedupe/ordering helper, called directly.

    Order is load-bearing: each window's prompt asks for the *most important*
    keywords first, so truncating the union to the limit keeps the best ones
    rather than an arbitrary slice of a set.
    """

    def setUp(self):
        self.clean = _lift("_clean_keywords")

    def test_it_lowercases_and_strips(self):
        self.assertEqual(
            self.clean(["  Atlas Migration ", "HEDRON", "acme corp"]),
            ["atlas migration", "hedron", "acme corp"],
        )

    def test_dedupe_is_case_insensitive(self):
        self.assertEqual(self.clean(["Atlas", "atlas", "ATLAS", " atlas "]), ["atlas"])

    def test_order_is_first_seen(self):
        self.assertEqual(self.clean(["c", "a", "b", "a"]), ["c", "a", "b"])

    def test_blanks_and_non_strings_are_dropped(self):
        self.assertEqual(self.clean(["a", "", "   ", None, 7, [], {}, "b"]), ["a", "b"])

    def test_none_and_empty_input_yield_nothing(self):
        self.assertEqual(self.clean(None), [])
        self.assertEqual(self.clean([]), [])

    def test_the_limit_applies_only_when_given_and_takes_from_the_front(self):
        # One fact about `limit`: absent means no truncation, and a limit is a
        # ceiling on a first-seen list rather than a set-ordering. Each case
        # carries its own expected list.
        cases = (
            ("no limit", 0, list("abcdefghij")),
            ("limit of 0 is also no limit", 0, list("abcdefghij")),
            ("limit above the length", 20, list("abcdefghij")),
            ("limit below the length keeps the front", 3, ["a", "b", "c"]),
            ("limit of one", 1, ["a"]),
        )
        for label, limit, expected in cases:
            with self.subTest(label):
                self.assertEqual(self.clean(list("abcdefghij"), limit=limit), expected)


class KeywordWindowTests(unittest.TestCase):
    """Keywords must come from the whole entry, not its first 1500 characters.

    The old code sent ``text[:1500]``, so on a 40k transcription the keywords
    described its opening. A query about anything in the last thirty pages then
    scored as though the entry had never mentioned it -- the boost simply was not
    there, with no error anywhere to explain the missing relevance.
    """

    def setUp(self):
        self.prompts = []
        self.models = []
        self.recorder = _Recorder()
        # 12k chars of non-repetitive content -> three 6k windows.
        self.body = "".join(f"paragraph {i:06d}. " for i in range(800))
        self.marker = "HEDRON-ATLAS-PILOT"

    def _extractor(self, responder, **overrides):
        async def llm(prompt, system=None, num_predict=None, model=None, timeout=None,
                      label=None, format=None, **kwargs):
            # The call site now names the extraction model explicitly, so the
            # stub must accept it. It also asserts below that the model it is
            # handed is the extraction one and not a leftover default.
            self.prompts.append(prompt)
            self.models.append(model)
            return responder(prompt, len(self.prompts))

        return _lift_keyword_extractor(llm, self.recorder, **overrides)

    @staticmethod
    def _reply(*keywords):
        return json.dumps({"keywords": list(keywords)})

    def test_one_model_call_per_window_at_both_ends_of_the_range(self):
        # The property is one call per window, so both ends of the range belong
        # in one test: a regression back to a single call still passes on the
        # short entry alone. Per-case expected call count and expected result.
        cases = (
            ("short entry", "Alice called Bob about the migration.",
             lambda n: self._reply("atlas"), 1, ["atlas"]),
            ("12k entry, three windows", self.body,
             lambda n: self._reply(), 3, []),
        )
        for label, body, reply, expected_calls, expected_out in cases:
            with self.subTest(label):
                self.prompts = []
                self.models = []
                extract = self._extractor(lambda p, n: reply(n))
                out = asyncio.run(extract("Tuesday", body))
                self.assertEqual(len(self.prompts), expected_calls,
                                 msg=f"got {len(self.prompts)} prompts")
                self.assertEqual(out, expected_out)

    def test_the_extraction_model_is_the_one_actually_called(self):
        """Behavioural, not a source check: the model is read off the call.

        The stub records the `model=` it was handed, so this asserts the real
        value rather than that the source mentions the constant. Keyword
        extraction is the role that moved onto MEM_TINY_MODEL; if the call
        site silently reverts to inheriting SMALL_MODEL the extraction still
        works and still returns keywords, just with the slower, more inventive
        model -- and nothing else in the suite would notice.
        """
        extract = self._extractor(lambda p, n: self._reply("atlas"))
        asyncio.run(extract("Tuesday", "Alice called Bob about the migration."))
        self.assertEqual(self.models, ["stub-extract-model"])

    def test_the_prompt_carries_text_past_the_old_1500_char_cut(self):
        """The defect itself, stated as an assertion."""
        body = ("padding. " * 200) + self.marker + " " + ("tail. " * 400)

        def responder(prompt, _n):
            return self._reply("atlas-pilot") if self.marker in prompt else self._reply()

        extract = self._extractor(responder)
        out = asyncio.run(extract("Tuesday", body))
        self.assertIn(
            "atlas-pilot", out, "a keyword visible only late in the entry was lost"
        )

    def test_the_window_results_are_unioned_and_deduped(self):
        # One claim about combining the per-window lists: their union, deduped,
        # in first-seen order. The duplicated case is the same operation on a
        # different input, not a second property.
        cases = (
            ("distinct keyword per window", lambda n: self._reply(f"kw{n}"),
             ["kw1", "kw2", "kw3"]),
            ("the same keyword in every window", lambda n: self._reply("atlas", "atlas"),
             ["atlas"]),
        )
        for label, reply, expected in cases:
            with self.subTest(label):
                self.prompts = []
                extract = self._extractor(lambda p, n: reply(n))
                self.assertEqual(asyncio.run(extract("Tuesday", self.body)), expected)

    def test_the_entry_name_reaches_every_window(self):
        """A window from the middle has no other way to know which entry it is."""
        extract = self._extractor(lambda p, n: self._reply())
        asyncio.run(extract("Weekly retro", self.body))
        self.assertEqual(len(self.prompts), 3)
        for prompt in self.prompts:
            self.assertIn("Weekly retro", prompt)

    def test_a_failing_window_is_skipped_and_the_others_survive(self):
        # Two ways a window fails to produce keywords -- it raises, or it
        # answers with something that is not a keyword object -- and one claim
        # either way: the windows that worked still apply. Each case names the
        # window it fails and its own expected union.
        def raises_on(index):
            def responder(_p, n):
                if n == index:
                    raise RuntimeError("ollama timeout")
                return self._reply(f"kw{n}")
            return responder

        def unparseable_first(_p, n):
            return "sorry, I cannot help" if n == 1 else self._reply("kw2")

        cases = (
            ("middle window raises", raises_on(2), ["kw1", "kw3"]),
            ("first window is unparseable", unparseable_first, ["kw2"]),
        )
        for label, responder, expected in cases:
            with self.subTest(label):
                self.prompts = []
                extract = self._extractor(responder)
                self.assertEqual(asyncio.run(extract("Tuesday", self.body)), expected)

    def test_a_fenced_reply_is_still_parsed(self):
        extract = self._extractor(lambda p, n: "```json\n" + self._reply("atlas") + "\n```")
        self.assertEqual(asyncio.run(extract("Tuesday", "short entry")), ["atlas"])

    def test_the_union_is_capped_but_keeps_the_front(self):
        extract = self._extractor(lambda p, n: self._reply("a", "b", "c"), KEYWORD_LIMIT=2)
        self.assertEqual(asyncio.run(extract("Tuesday", "short")), ["a", "b"])

    def test_a_very_long_entry_warns_instead_of_truncating(self):
        """A cap on the window count would restore the silent tail-drop."""
        body = "word " * 60000
        extract = self._extractor(lambda p, n: self._reply("kw"))
        asyncio.run(extract("Tuesday", body))
        self.assertTrue(
            any("MEM_KEYWORD_WINDOW" in w for w in self.recorder.warnings),
            f"expected a cost warning, got {self.recorder.warnings}",
        )

    def test_no_error_leaves_a_save_blocked(self):
        """The contract: keyword extraction is best-effort and returns []."""

        async def llm(prompt, system=None, num_predict=None, label=None):
            raise RuntimeError("ollama down")

        extract = _lift_keyword_extractor(llm, self.recorder)
        self.assertEqual(asyncio.run(extract("Tuesday", "some content")), [])


class DiarySignalDriverTests(unittest.TestCase):
    """The save path's interleaved extraction, driven.

    ``extract_diary_signals`` pairs the two passes per window so the second
    call of each window is a prompt-cache hit. That pairing is a property of
    the call site, not of either helper: run the windows in the wrong order,
    or run the passes back to back over the whole entry, and every behavioural
    test of the helpers still passes while the cache never fires.
    """

    def _driver(self, kw_llm, ppl_llm):
        recorder = _Recorder()

        def keep_names(names):
            # Mirrors clean_extracted_people_names' contract the driver relies
            # on: dedupe across the union, because a name spanning the window
            # overlap is found twice.
            seen, out = set(), []
            for name in names or []:
                key = name.strip().lower()
                if key and key not in seen:
                    seen.add(key)
                    out.append(name.strip())
            return out

        namespace = {
            "text_windows": text_windows,
            "_EXTRACT_WINDOW": 6000,
            "_EXTRACT_OVERLAP": 600,
            "_EXTRACT_WARN_WINDOWS": 6,
            "KEYWORD_LIMIT": 20,
            "logger": recorder,
            "_clean_keywords": _lift("_clean_keywords"),
            "clean_extracted_people_names": keep_names,
            "_extract_keywords_for_window": _lift(
                "_extract_keywords_for_window",
                get_llm_response=kw_llm,
                _EXTRACT_PREAMBLE="shared preamble",
                _KEYWORD_EXTRACT_TASK="kw task instruction",
                KEYWORD_JSON_SCHEMA={"type": "object"},
                _clean_keywords=_lift("_clean_keywords"),
                TINY_MODEL="stub-extract-model",
            TINY_LLM_URL="http://test-ollama",
                logger=recorder,
            ),
            "_extract_names_for_window": _lift(
                "_extract_names_for_window",
                get_extraction_response=ppl_llm,
                _EXTRACT_PREAMBLE="shared preamble",
                _PEOPLE_EXTRACT_TASK="people task instruction",
                PEOPLE_JSON_SCHEMA={"type": "array"},
                TINY_MODEL="stub-extract-model",
            TINY_LLM_URL="http://test-ollama",
                PEOPLE_EXTRACT_MAX_TOKENS=800,
                parse_people_name_array=parse_people_name_array,
                clean_extracted_people_names=keep_names,
                logger=recorder,
            ),
        }
        return _lift("extract_diary_signals", **namespace), recorder

    def test_the_two_calls_of_a_window_share_the_prefix(self):
        """The whole point: same system message and the same user text up to
        the task tail. The instruction travels at the END of the user message,
        so the keyword call pays the prompt evaluation and the people call of
        the same window is a cache hit up to its instruction."""
        order = []

        async def kw_llm(prompt, system=None, **kw):
            order.append(("kw", prompt, system))
            return json.dumps({"keywords": ["alpha"]})

        async def ppl_llm(prompt, system=None, **kw):
            order.append(("ppl", prompt, system))
            return '["Anna Weber"]'

        content = "word " * 1400  # 7000 chars -> two 6000/600 windows
        driver, _ = self._driver(kw_llm, ppl_llm)
        keywords, names = asyncio.run(driver("Handover", content))
        self.assertEqual([tag for tag, _, _ in order], ["kw", "ppl", "kw", "ppl"])
        # Each pair is one window: the identical window text under the
        # identical name lead — the shared prefix — with only the task
        # instruction differing at the tail, and the identical preamble as
        # the system message in front of both.
        window1 = f"Handover\n{content[:6000]}"
        window2 = f"Handover\n{content[5400:]}"
        self.assertEqual(order[0][1], f"{window1}\n\nkw task instruction")
        self.assertEqual(order[1][1], f"{window1}\n\npeople task instruction")
        self.assertEqual(order[2][1], f"{window2}\n\nkw task instruction")
        self.assertEqual(order[3][1], f"{window2}\n\npeople task instruction")
        self.assertEqual(os.path.commonprefix([order[0][1], order[1][1]]),
                         f"{window1}\n\n", msg="the shared user-text prefix diverged")
        self.assertEqual(order[0][2], "shared preamble")
        self.assertEqual(order[1][2], "shared preamble")
        self.assertEqual((keywords, names), (["alpha"], ["Anna Weber"]))

    def test_a_failing_keyword_window_does_not_discard_the_names(self):
        calls = []

        async def kw_llm(prompt, system=None, **kw):
            calls.append("kw")
            raise RuntimeError("boom")

        async def ppl_llm(prompt, system=None, **kw):
            calls.append("ppl")
            return '["Anna Weber"]'

        driver, _ = self._driver(kw_llm, ppl_llm)
        keywords, names = asyncio.run(driver("", "Anna Weber writes."))
        self.assertEqual(calls, ["kw", "ppl"])
        self.assertEqual(keywords, [])
        self.assertEqual(names, ["Anna Weber"])

    def test_a_failing_people_window_does_not_discard_the_keywords(self):
        async def kw_llm(prompt, system=None, **kw):
            return json.dumps({"keywords": ["alpha"]})

        async def ppl_llm(prompt, system=None, **kw):
            raise RuntimeError("boom")

        driver, _ = self._driver(kw_llm, ppl_llm)
        keywords, names = asyncio.run(driver("", "Anna Weber writes."))
        self.assertEqual(keywords, ["alpha"])
        self.assertEqual(names, [])


class DiarySignalCallSiteTests(unittest.TestCase):
    """The save paths must run the interleaved driver and hand its names over.

    A helper tested in isolation is not a test of its call site: the old save
    path re-read the whole entry a second time inside `_auto_link_people`,
    and no behavioural test of the driver could see that.
    """

    def test_the_save_path_extracts_both_signals_in_one_pass(self):
        _source, _tree, _target, segment = _segment("db_save_diary")
        self.assertTrue(
            "await extract_diary_signals(name or \"\", content)" in segment,
            msg="db_save_diary must call the interleaved driver",
        )
        self.assertTrue(
            "_auto_link_people(doc_id, content, user_id, names=people_names)" in segment,
            msg="the extracted names must reach the binder without a second extraction",
        )

    def test_the_update_path_extracts_both_signals_in_one_pass(self):
        _source, _tree, _target, segment = _segment("db_update_diary")
        self.assertTrue(
            "await extract_diary_signals(new_name or \"\", new_content)" in segment,
            msg="db_update_diary must call the interleaved driver",
        )
        self.assertTrue(
            "_auto_link_people(entry_id, new_content, user_id, names=people_names)" in segment,
            msg="the extracted names must reach the binder without a second extraction",
        )


class KeywordSourceTests(unittest.TestCase):
    """Two assertions about the call site rather than the behaviour.

    The behavioural tests above would all still pass if the old truncation were
    reintroduced *alongside* the window loop, so pin the shape too.
    """

    def setUp(self):
        _source, _tree, _target, self.body = _segment("extract_diary_keywords")

    def test_the_window_helper_is_actually_used(self):
        # assertTrue rather than assertIn: the haystack is a whole function and
        # assertIn echoes both operands into the report.
        self.assertTrue(
            "text_windows(content, KEYWORD_EXTRACT_WINDOW, KEYWORD_EXTRACT_OVERLAP)" in self.body,
            "extract_diary_keywords no longer windows the content",
        )

    def test_neither_the_text_nor_the_window_list_is_sliced(self):
        # Two absences, one claim: this function takes no prefix of the entry
        # and no prefix of the window list. Each is checked on its own needle,
        # and the presence assertion runs first so an empty or unparseable
        # segment cannot make both negatives vacuous.
        self.assertTrue(
            "text_windows(content, KEYWORD_EXTRACT_WINDOW, KEYWORD_EXTRACT_OVERLAP)" in self.body,
            "refusing to slice is only meaningful while the content is windowed",
        )
        with self.subTest("the old 1500-char prefix slice"):
            self.assertFalse("text[:1500]" in self.body,
                             "the silent 1500-char truncation is back")
        with self.subTest("no cap on the number of windows"):
            self.assertNotRegex(
                self.body, r"windows\[:\s*\d+\s*\]", "windows must not be sliced to a cap"
            )
        # The two needles above are spellings of the defect; the walk is the
        # rule, so a rewrite to `body[:1500]` under another name is caught too.
        # A docstring quoting the old slice is an ast.Constant and cannot trip it.
        for node in ast.walk(ast.parse(self.body)):
            if not isinstance(node, ast.Slice) or node.lower is not None:
                continue
            upper = node.upper
            if isinstance(upper, ast.Constant) and isinstance(upper.value, int):
                self.fail("a numeric prefix slice is back in extract_diary_keywords: "
                          f"{ast.get_source_segment(self.body, node)}")


class DegenerateArrayParseTests(unittest.TestCase):
    """A model that never closes its array must not cost us the names in it.

    Measured on a real 30k-char diary entry: one 6000-char window enumerated
    ten correct names and then repeated the same name two hundred times
    without ever emitting the closing bracket. The old `re.search(r"\\[.*\\]")`
    found nothing, the window was skipped, and ten good names were lost with
    no error logged. Raising num_predict does not fix it -- the repetition is
    the fault, it just runs longer.
    """

    def test_a_well_formed_array_of_names_parses_exactly(self):
        # One property -- well-formed input is returned verbatim -- over the
        # three shapes that used to need different handling. Each case carries
        # the raw text and the exact names it must yield.
        cases = (
            ("plain array", '["Alice Smith", "Bob Jones"]',
             ["Alice Smith", "Bob Jones"]),
            ("fenced in a json block", '```json\n["Alice"]\n```', ["Alice"]),
            ("escaped quotes inside a name", '["Ann \\"Annie\\" Lee"]',
             ['Ann "Annie" Lee']),
        )
        for label, raw, expected in cases:
            with self.subTest(label):
                self.assertEqual(parse_people_name_array(raw), expected)

    def test_input_that_is_not_a_name_array_yields_nothing(self):
        # One property -- nothing that is not an array of names returns names --
        # and refusing is the safe direction, because an invented name becomes a
        # MENTIONS edge. Prose, an empty answer and a JSON *object* all fall here.
        cases = (
            ("a sentence that found nobody", "I could not find any people."),
            ("an empty reply", ""),
            ("prose with no bracket", "no bracket here"),
            ("a json object, not an array", '{"names": ["Alice"]}'),
        )
        for label, raw in cases:
            with self.subTest(label):
                self.assertIsNone(parse_people_name_array(raw))

    def test_a_repeating_unterminated_array_yields_the_good_prefix(self):
        raw = '["Priyanka", "Siarhei Bahdanau", "Tim Lohmann"' + ', "Siarhei Bahdanau"' * 300
        names = parse_people_name_array(raw)
        self.assertIsNotNone(names, msg="an unterminated array must not be discarded")
        self.assertEqual(names[:3], ["Priyanka", "Siarhei Bahdanau", "Tim Lohmann"],
                         msg="names emitted before the degenerate tail are as "
                             "trustworthy as any other extraction")


class ReclassifyIsScopeOnlyTests(unittest.TestCase):
    """A reclassify must not re-run participant extraction.

    ``_classify_and_link_diary`` used to call a *private* copy of people
    extraction before doing anything else. That copy lived in
    migrate_client_context.py and resolved to ``SMALL_MODEL``, while the real
    one -- ``diary_manager._auto_link_people``, called on save, on update, and
    by the UI's "Extract participants" -- resolves to ``TINY_MODEL``. So the
    same task existed twice on two different models, and a user clicking
    "Reclassify scope" silently rewrote MENTIONS edges using the slower one.

    This is behavioural, not a source check. ``assertNotIn("_extract_people_
    names", body)`` would pass against the defect the first time it was written
    and then rot with the refactor, and worse: a twin defined in another module
    is invisible to a substring guard on this function altogether. The names are
    bound as stubs that raise if called, so the only way this passes is if the
    function genuinely does not reach them.
    """

    MODULE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                          "src/mem_mcp/domain/migrate_client_context.py")

    def _lift(self, **overrides):
        with open(self.MODULE, "r", encoding="utf-8") as handle:
            source = handle.read()
        target = next(
            node for node in ast.walk(ast.parse(source))
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == "_classify_and_link_diary"
        )
        segment = ast.get_source_segment(source, target)

        def _forbidden(*_a, **_k):
            raise AssertionError(
                "reclassify called people extraction; it must classify scope only"
            )

        namespace = {
            # The lifted body is an async def, so it closes over asyncio.
            "asyncio": asyncio,
            "_extract_people_names": _forbidden,
            "_link_missing_people": _forbidden,
            "_auto_link_people": _forbidden,
            "db_find_people_matches": _forbidden,
            "resolve_people_candidates": _forbidden,
        }
        namespace.update(overrides)
        exec(segment, namespace)  # noqa: S102 - executing our own source
        return namespace["_classify_and_link_diary"]

    def test_a_reclassify_never_reaches_a_people_extractor(self):
        # Every collaborator the function needs for the *scope* verdict is
        # stubbed so the body runs to completion without a database. The
        # unanimous-MENTIONS fast path is the interesting one: it READS the
        # edges people extraction writes, so a stubbed match on it proves the
        # read survives the write's removal.
        linked = {"value": False}

        class _Sem:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_exc):
                return False

        def _fast(*_a, **_k):
            return ("EPAM", None)

        async def _stamp(*_a, **_k):
            return None

        def _write(*_a, **_k):
            # _write_related_links is sync (migrate_client_context.py:501).
            # An async stub here is awaited-never, and the resulting
            # RuntimeWarning is the only thing that says so.
            return None

        async def _classify_scope_full(_body, _clients):
            return ("EPAM", None, [], True)

        def _resolve(name, *rest):
            # db_resolve_client / db_resolve_context are sync; making the stub
            # async would fail on a subscript rather than on the thing under
            # test, which hides the real assertion.
            return {"id": "c1", "name": name}

        async def _link_diary(*_a, **_k):
            return None

        async def _link_ctx(*_a, **_k):
            return None

        def _enriched(*_a, **_k):
            return "entry text"

        fn = self._lift(
            sem=_Sem, _fast_diary_scope=_fast,
            _enriched_diary_text=_enriched,
            classify_scope_full=_classify_scope_full,
            _stamp_scope_checked=_stamp,
            _write_related_links=_write,
            db_resolve_client=_resolve,
            db_resolve_context=_resolve,
            link_diary_to_client=_link_diary,
            link_diary_to_context=_link_ctx,
            _related_clients_for=lambda *_a, **_k: [],
            logger=_Recorder(),
        )

        item = {"id": "d1", "content": "Alice Smith and Bob Jones met.",
                "name": "entry", "keywords": []}
        linked["value"] = asyncio.run(fn(item, [{"name": "EPAM"}], "u1", _Sem(), None, None, None))
        self.assertTrue(linked["value"],
                        msg="the stubbed scope path stopped linking, so this test "
                            "is no longer exercising the reclassify body")

    def test_the_duplicate_extractors_are_gone_from_the_module(self):
        """The twin itself, not just its call site.

        Both copies were removed rather than one of them. Leaving a dead
        private copy of an extractor that routes to the wrong model is an
        invitation to wire it back up, and the model routing would be the
        subtle part -- it would still pass every behavioural test, because
        nobody would be calling it.
        """
        with open(self.MODULE, "r", encoding="utf-8") as handle:
            source = handle.read()
        for name in ("_PEOPLE_SYSTEM", "_extract_people_names",
                     "_link_missing_people", "_existing_auto_people",
                     "_diary_has_mentions"):
            needle = f"def {name}"
            self.assertFalse(needle in source, f"{name} is still defined here")
            needle = f"{name} ="
            self.assertFalse(needle in source, f"{name} is still assigned here")

    def test_the_real_extractor_is_still_reachable_from_the_save_path(self):
        """The other half of the fix: extraction must not have been removed.

        Deleting the twin is only correct while diary_manager still owns the
        job. A future edit that removes both leaves an entry whose MENTIONS
        edges are never written, and no test in this file would notice -- the
        windowing tests lift diary_manager's own function and would keep
        passing on a code path nothing calls.
        """
        with open(DIARY_MANAGER, "r", encoding="utf-8") as handle:
            diary = handle.read()
        self.assertTrue("async def _auto_link_people(" in diary,
                        msg="diary_manager no longer owns people extraction")
        for caller, path in (("_auto_link_people(doc_id", diary),
                             ("_auto_link_people(entry_id", diary)):
            self.assertTrue(caller in path,
                            msg=f"the save/update path no longer calls {caller}")

    def test_reclassify_still_reads_mentions_as_scope_evidence(self):
        """Scope classification depends on MENTIONS, so it must keep reading them.

        This is why deleting the write is safe rather than a regression: the
        unanimous-MENTIONS fast path in _fast_diary_scope is the strongest
        signal the classifier gets, and clear_scope_links_batch deletes only
        FOR_CLIENT and IN_CONTEXT. The evidence a reclassify reads is written
        by the save path and survives the clear.
        """
        with open(self.MODULE, "r", encoding="utf-8") as handle:
            source = handle.read()
        tree = ast.parse(source)
        fast = next(
            node for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and node.name == "_fast_diary_scope"
        )
        segment = ast.get_source_segment(source, fast)
        self.assertTrue("MENTIONS" in segment,
                        msg="_fast_diary_scope no longer reads MENTIONS edges")

        clear = next(
            node for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef)
            and node.name == "clear_scope_links_batch"
        )
        clear_src = ast.get_source_segment(source, clear)
        self.assertTrue("FOR_CLIENT|IN_CONTEXT" in clear_src,
                        msg="the scope clear no longer names both edge types")
        self.assertFalse("MENTIONS" in clear_src,
                         msg="the scope clear must not delete MENTIONS -- that "
                             "would destroy the evidence the fast path reads")




def _lift_tool(node_name, namespace):
    """Lift a tool out of mcp_tools.py.

    mcp_tools cannot be imported here (no fastmcp, no httpx), so the routing
    decision is exec'd from the real source rather than transcribed. A copied
    version would keep passing after the shipping tool was broken, which is the
    whole reason for lifting rather than rewriting.
    """
    with open(MCP_TOOLS, "r", encoding="utf-8") as handle:
        source = handle.read()
    tree = ast.parse(source)
    target = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == node_name
    )
    exec(compile(ast.get_source_segment(source, target),
                 "mcp_tools.py:" + node_name, "exec"), namespace)
    return namespace[node_name]


class _Row(dict):
    """A Neo4j record: attribute access, because the query aliases camelCase."""

    def __getattr__(self, key):
        try:
            return self[key]
        except KeyError as exc:
            raise AttributeError(key) from exc


class _FakeCypherSession:
    """Records the query and returns the rows the test chose.

    Cypher cannot be executed here, so these tests pin the query's *shape*
    separately from the mapping of a result row onto the returned dict. The
    shape is where both of the documented diary bugs live.
    """

    def __init__(self, rows):
        self.rows = rows
        self.queries = []

    def run(self, query, **params):
        self.queries.append((query, params))
        return self.rows

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeCypherDriver:
    def __init__(self, rows):
        self._session = _FakeCypherSession(rows)

    def session(self):
        return self._session


def _list_entries_runner(rows):
    driver = _FakeCypherDriver(rows)
    # diary_manager does `from datetime import datetime, timezone, timedelta`,
    # so the lifted code needs the *class*, not the module.
    fn = _lift("db_list_diary_entries",
               get_neo4j=lambda: driver,
               json=json,
               datetime=datetime.datetime,
               timezone=datetime.timezone,
               timedelta=datetime.timedelta,
               Optional=typing.Optional,
               # Phase 3: the RELEVANT_TO pass, which degrades to {} when the
               # driver is not wired for it. Sharing is off in these tests, so
               # the map is never consulted — but the name must resolve.
               _record_related_ids_sync=lambda driver, ids: {})

    def run(from_ts=None, to_ts=None):
        return fn("alice", from_ts, to_ts)

    run.driver = driver
    run.session = driver._session
    return run


class ListDiaryEntriesTests(unittest.TestCase):
    """list_diary_entries must report scope, and must report it once.

    Two documented defects shaped this. Diary scope lives on the FOR_CLIENT /
    IN_CONTEXT *edges* -- no DiaryEntry node carries a clientId property at
    all, that key is Qdrant-only -- so a property read answers None for every
    entry and the whole vault looks unclassified. And a chain of OPTIONAL
    MATCHes returns the product of the rows each produces, so an entry with one
    client and one project comes back twice unless every pattern is closed by
    an aggregating WITH, the trailing one included.
    """

    SCOPED = [_Row({
        "id": "e1", "timestamp": "2026-05-15T14:30:00", "name": "Handover",
        "metadata": '{"original_file": "handover.md"}',
        "clientName": "Deutsche Bank (DB)",
        "contextName": "DB AI Adoption",
    })]

    def test_it_returns_one_dict_per_entry_with_the_documented_keys(self):
        entries = _list_entries_runner(self.SCOPED)()
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        for key in ("id", "timestamp", "name", "original_file", "client",
                    "context"):
            self.assertIn(key, entry, f"{key} is documented in the tool "
                                      "description and must be present")
        # Names only. The ids are deliberately absent: diary_save_entry takes
        # client/context by name, so an id here would not round-trip, and
        # returning both invites a caller to pick the wrong one.
        self.assertNotIn("clientId", entry)
        self.assertNotIn("contextId", entry)
        self.assertIsInstance(entry, dict,
                              "the tool description documents named fields; a "
                              "tuple makes that description unreadable")

    def test_scope_comes_back_as_the_stored_spelling(self):
        entry = _list_entries_runner(self.SCOPED)()[0]
        self.assertEqual(entry["client"], "Deutsche Bank (DB)")
        self.assertEqual(entry["context"], "DB AI Adoption")

    def test_the_original_file_is_reported(self):
        self.assertEqual(_list_entries_runner(self.SCOPED)()[0]["original_file"],
                         "handover.md")

    def test_the_longer_metadata_spelling_is_read_too(self):
        row = _Row(dict(self.SCOPED[0],
                        metadata='{"original_filename": "long-form.md"}'))
        self.assertEqual(_list_entries_runner([row])()[0]["original_file"],
                         "long-form.md")

    def test_an_unscoped_entry_reports_null_rather_than_a_guess(self):
        row = _Row({"id": "e2", "timestamp": "2026-05-15T10:00:00",
                    "name": "Standup", "metadata": None,
                    "clientName": None, "contextName": None})
        entry = _list_entries_runner([row])()[0]
        self.assertIsNone(entry["client"])
        self.assertIsNone(entry["context"])
        self.assertEqual(entry["original_file"], "")

    def test_a_nameless_entry_is_labelled_rather_than_null(self):
        row = _Row({"id": "e3", "timestamp": None, "name": None,
                    "metadata": None, "clientName": None, "contextName": None})
        entry = _list_entries_runner([row])()[0]
        self.assertEqual(entry["name"], "Unnamed")
        self.assertIsNone(entry["timestamp"])

    def test_metadata_stored_as_a_map_is_not_raised_on(self):
        row = _Row(dict(self.SCOPED[0], metadata={"original_file": "map.md"}))
        self.assertEqual(_list_entries_runner([row])()[0]["original_file"],
                         "map.md")

    def test_the_query_reads_scope_from_the_edges_not_from_properties(self):
        run = _list_entries_runner(self.SCOPED)
        run()
        query = run.session.queries[0][0]
        self.assertIn("FOR_CLIENT", query)
        self.assertIn("IN_CONTEXT", query)
        # The trap this guards: a DiaryEntry has no clientId property to read,
        # so a property read is silently None for every entry in the vault.
        self.assertNotRegex(query, r"\bd\.clientId\b")
        self.assertNotRegex(query, r"\bd\.contextId\b")

    def test_every_optional_match_is_closed_by_an_aggregating_with(self):
        run = _list_entries_runner(self.SCOPED)
        run()
        query = run.session.queries[0][0]

        # Split the query at each OPTIONAL MATCH. Every segment from one match
        # to the next (or to RETURN) must contain a `collect(` -- that is the
        # aggregation that collapses the pattern's rows back to the entry's own.
        # The trailing segment is the one that gets forgotten: collapsing every
        # pattern *except* the last turns a mentions x relevant product into a
        # single relevant multiplier, which is a bug this repo shipped once.
        segments = re.split(r"OPTIONAL\s+MATCH", query)
        self.assertEqual(len(segments) - 1, 2,
                         "precondition: both scope edges are read")
        for index, segment in enumerate(segments[1:], start=1):
            # Only the *next* pattern or the RETURN ends the span. A WITH is
            # what is supposed to close it, so cutting on it would skip the
            # very collect() being looked for.
            tail = re.split(r"\b(?:OPTIONAL\s+MATCH|RETURN)\b", segment, 1)[0]
            self.assertIn("collect(", tail,
                          f"OPTIONAL MATCH #{index} is not closed by an "
                          "aggregating WITH before the next clause, so the "
                          "rows each pattern produces multiply together")

    def test_the_defaults_are_the_last_thirty_days(self):
        run = _list_entries_runner(self.SCOPED)
        run()
        params = run.session.queries[0][1]
        # Phase 3: the owner filter is a widened id list now, not a single user.
        self.assertEqual(params["ownerIds"], ["alice"])
        self.assertTrue(params["fromTs"] < params["toTs"])
        span = (datetime.datetime.fromisoformat(params["toTs"])
                - datetime.datetime.fromisoformat(params["fromTs"]))
        self.assertEqual(span.days, 30)

    def test_an_explicit_range_is_passed_through(self):
        run = _list_entries_runner(self.SCOPED)
        run("2026-01-01T00:00:00", "2026-02-01T00:00:00")
        params = run.session.queries[0][1]
        self.assertEqual(params["fromTs"], "2026-01-01T00:00:00")
        self.assertEqual(params["toTs"], "2026-02-01T00:00:00")


class _Result(list):
    def single(self):
        return self[0] if self else None


class _WriteSession:
    """Records every statement; returns `rows` from the read."""

    def __init__(self, rows):
        self.rows = rows
        self.statements = []

    def run(self, query, **params):
        self.statements.append((query, params))
        return _Result(self.rows)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _WriteDriver:
    def __init__(self, rows):
        self._session = _WriteSession(rows)

    def session(self):
        return self._session


class _FakeQdrant:
    def __init__(self, fail=False):
        self.patches = []
        self._fail = fail

    async def set_payload(self, collection_name=None, payload=None, points=None):
        if self._fail:
            raise RuntimeError("qdrant is down")
        self.patches.append({"collection": collection_name, "payload": payload,
                             "points": list(points or [])})


class _MetaRecorder:
    def __init__(self):
        self.warnings = []
        self.debugs = []

    def warning(self, message, *a, **k):
        self.warnings.append(str(message))

    def debug(self, message, *a, **k):
        self.debugs.append(str(message))

    def __getattr__(self, _name):
        return lambda *a, **k: None


class _Result(list):
    def single(self):
        return self[0] if self else None


class _WriteSession:
    """Records every statement; returns `rows` from the read."""

    def __init__(self, rows):
        self.rows = rows
        self.statements = []

    def run(self, query, **params):
        self.statements.append((query, params))
        return _Result(self.rows)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _WriteDriver:
    def __init__(self, rows):
        self._session = _WriteSession(rows)

    def session(self):
        return self._session


class _FakeQdrant:
    def __init__(self, fail=False):
        self.patches = []
        self._fail = fail

    async def set_payload(self, collection_name=None, payload=None, points=None):
        if self._fail:
            raise RuntimeError("qdrant is down")
        self.patches.append({"collection": collection_name, "payload": payload,
                             "points": list(points or [])})


class _MetaRecorder:
    def __init__(self):
        self.warnings = []
        self.debugs = []

    def warning(self, message, *a, **k):
        self.warnings.append(str(message))

    def debug(self, message, *a, **k):
        self.debugs.append(str(message))

    def __getattr__(self, _name):
        return lambda *a, **k: None


class DiaryMetadataUpdateTests(unittest.TestCase):
    """Metadata has to be changeable without resending the body.

    ``db_save_diary`` writes ``SET d.content = $content`` unconditionally, so
    there is no way to attach a filename to an entry whose body the caller
    cannot afford to read back, embed and re-keyword. Sending an empty body is
    not a no-op there; it is the loss. This is that other path, and the
    properties worth pinning are the ones a caller cannot see: the merge, the
    absence of an embed, and the chunk family.
    """

    EXISTING = {"metadata": '{"original_file": "old.md", "keywords": "epam, sap"}',
                "timestamp": "2026-05-15T14:30:00"}

    def _run(self, rows=None, qdrant=None, fail_qdrant=False):
        rows = self.EXISTING if rows is None else rows
        driver = _WriteDriver([rows] if rows is not False else [])
        qdrant = qdrant if qdrant is not None else _FakeQdrant(fail=fail_qdrant)
        published = []
        recorder = _MetaRecorder()

        async def get_qdrant():
            return qdrant

        async def publish(user_id, kind, payload):
            published.append((user_id, kind, payload))

        async def fake_targets(qdrant_arg, record_id, collection):
            return ["e1", "e1-chunk1", "e1-chunk2"]

        stub = type(sys)("client_manager")
        stub._scope_targets = fake_targets
        saved = sys.modules.get("client_manager")
        sys.modules["client_manager"] = stub
        self.addCleanup(lambda: sys.modules.__setitem__("client_manager", saved)
                        if saved is not None
                        else sys.modules.pop("client_manager", None))

        fn = _lift("db_update_diary_metadata",
                   get_neo4j=lambda: driver,
                   get_qdrant=get_qdrant,
                   publish_db_event=publish,
                   DIARY_COLLECTION="ea_diary",
                   json=json,
                   logger=recorder,
                   Optional=typing.Optional)
        result = asyncio.run(fn("e1", "alice", {"original_file": "new.md"}))
        return result, driver._session, qdrant, recorder, published

    def test_the_new_value_wins_and_the_other_keys_survive(self):
        result, _, _, _, _ = self._run()
        self.assertEqual(result["original_file"], "new.md")
        self.assertEqual(result["keywords"], "epam, sap",
                         "sending one field must add it, not replace the rest — "
                         "a caller that cannot see the current metadata could "
                         "only assume a replace")

    def test_the_body_is_never_written(self):
        _, session, _, _, _ = self._run()
        writes = [q for q, _ in session.statements if " SET " in q.upper()]
        self.assertEqual(len(writes), 1, "precondition: one write was issued")
        for query in writes:
            self.assertNotIn("d.content", query,
                             "this path exists precisely so the body is left "
                             "alone; a SET on it would be the bug it replaces")
            self.assertNotIn("d.name", query)
            self.assertNotIn("d.timestamp", query)

    def test_no_embedding_and_no_llm_call_are_reachable(self):
        # The reason to have this path at all. Both are awaited inside
        # db_save_diary/db_update_diary; a re-embed of a 40k entry is the cost
        # this avoids, and a keyword regeneration is an LLM call to arrive at
        # the same string.
        _source, _tree, node, segment = _segment("db_update_diary_metadata")
        for name in ("get_embedding", "extract_diary_keywords", "get_llm_response",
                     "_upsert_diary_points", "_auto_link_people", "replace=True"):
            self.assertNotIn(name, segment,
                             f"{name} must not appear on the metadata-only "
                             "path; the entry's text is not changing")

    def test_the_whole_chunk_family_is_patched_not_one_point(self):
        _, _, qdrant, _, _ = self._run()
        self.assertEqual(len(qdrant.patches), 1)
        patch = qdrant.patches[0]
        self.assertEqual(patch["collection"], "ea_diary")
        # Chunk 0 keeps the record id, so addressing one point by it looks right
        # until the entry is long enough to chunk — then the other chunks keep
        # the previous metadata.
        self.assertEqual(patch["points"], ["e1", "e1-chunk1", "e1-chunk2"])
        self.assertEqual(patch["payload"]["metadata"]["original_file"], "new.md")

    def test_a_missing_entry_is_reported_rather_than_created(self):
        result, session, _, _, _ = self._run(rows=False)
        self.assertIsNone(result)
        self.assertEqual(len(session.statements), 1,
                         "no write may be issued for an entry that is not there")

    def test_a_patch_failure_does_not_fail_the_write(self):
        # Neo4j holds the canonical value and a stale payload is recoverable by
        # any later reconcile pass; the reverse order would lose the edit.
        result, session, _, recorder, _ = self._run(fail_qdrant=True)
        self.assertEqual(result["original_file"], "new.md")
        self.assertEqual(len(session.statements), 2, "the Neo4j write still ran")
        self.assertTrue(recorder.warnings, "the failure must be logged, not silent")

    def test_the_change_is_published(self):
        _, _, _, _, published = self._run()
        self.assertEqual(len(published), 1)
        user_id, kind, payload = published[0]
        self.assertEqual((user_id, kind), ("alice", "diary_changed"))
        self.assertEqual(payload["id"], "e1")
        self.assertEqual(payload["date"], "2026-05-15")

    def test_metadata_stored_as_a_map_is_merged_too(self):
        result, _, _, _, _ = self._run(
            rows={"metadata": {"original_file": "old.md", "tags": "x"},
                  "timestamp": "2026-05-15T14:30:00"})
        self.assertEqual(result["original_file"], "new.md")
        self.assertEqual(result["tags"], "x")

    def test_a_non_dict_is_refused(self):
        with self.assertRaises(ValueError):
            asyncio.run(self._lifted()("e1", "alice", "not-a-dict"))

    def _lifted(self):
        driver = _WriteDriver([self.EXISTING])

        async def get_qdrant():
            return None

        async def publish(*a, **k):
            return None

        return _lift("db_update_diary_metadata",
                     get_neo4j=lambda: driver,
                     get_qdrant=get_qdrant,
                     publish_db_event=publish,
                     DIARY_COLLECTION="ea_diary",
                     json=json,
                     logger=_MetaRecorder(),
                     Optional=typing.Optional)


class DiarySaveEntryRoutingTests(unittest.TestCase):
    """An empty body must not become an empty entry.

    `diary_save_entry` routes on one condition — an `entryId` with a blank
    `content` means "metadata only" — and both mistakes available there are
    destructive. Routing that condition the other way runs `db_save_diary`,
    whose `SET d.content = $content` replaces the body: the caller asked to
    attach a filename and destroyed a 40k transcription, with nothing in the
    return value to say so. And an empty body with no `entryId` must be
    refused rather than stored, since it is indistinguishable from a mistake.
    """

    def _lift(self, **stubs):
        recorded = {"saved": [], "metadata": [], "deleted": [],
                    "mentions": []}

        async def db_update_diary_metadata(entry_id, user, metadata):
            recorded["metadata"].append((entry_id, user, metadata))
            return {**metadata, "keywords": "epam"}

        async def db_delete_diary(entry_id, user):
            recorded["deleted"].append((entry_id, user))

        async def sync_diary_mentions(entry_id, user, linked_facts):
            recorded["mentions"].append((entry_id, user, list(linked_facts)))
            return None

        async def db_save_diary(content, user, timestamp, name, **kw):
            recorded["saved"].append({"content": content, "user": user,
                                      "timestamp": timestamp, "name": name, **kw})
            return timestamp

        async def db_resolve_client(name, user):
            return {"id": "c1"}

        async def db_resolve_context(name, client_id, user):
            return {"id": "x1"}

        async def db_create_client(name, user):
            return "c-new"

        async def db_create_context(name, client_id, user):
            return "x-new"

        mem = type(sys)("mem")
        mem._current_user_value = "alice"
        mem._diary_id = lambda user, ts: f"id-{ts}"
        mem.db_update_diary_metadata = db_update_diary_metadata
        mem.db_delete_diary = db_delete_diary
        mem.sync_diary_mentions = sync_diary_mentions
        mem.db_save_diary = db_save_diary
        mem.db_resolve_client = db_resolve_client
        mem.db_resolve_context = db_resolve_context
        mem.db_create_client = db_create_client
        mem.db_create_context = db_create_context
        for name, value in stubs.items():
            setattr(mem, name, value)

        fn = _lift_tool("diary_save_entry", {
            "mem": mem,
            "_current_user": lambda: "alice",
            "Optional": typing.Optional,
        })
        return fn, recorded

    def _run(self, fn, recorded, **kw):
        """Call the tool, and turn an escape into an assertion failure.

        The tools raise `ValueError` to refuse a call, and these tests are
        about the calls that must be *accepted*. Letting the exception escape
        would report the defect as an error, which reads as a broken harness
        rather than as the guard having been removed. `assertRaises` is the
        right shape only for the tests that are *about* a refusal.
        """
        try:
            return asyncio.run(fn(**kw))
        except Exception as exc:
            self.fail(
                "diary_save_entry refused a call it must accept: "
                f"{type(exc).__name__}: {exc}"
            )

    def test_an_empty_body_with_an_id_updates_metadata_alone(self):
        fn, recorded = self._lift()
        result = asyncio.run(fn(content="", entryId="e1",
                                metadata={"original_file": "meeting.md"}))
        self.assertEqual(recorded["metadata"], [("e1", "alice",
                                                 {"original_file": "meeting.md"})])
        self.assertEqual(recorded["saved"], [],
                         "db_save_diary SETs d.content unconditionally; taking "
                         "that path here would wipe the entry's body")
        self.assertEqual(recorded["deleted"], [],
                         "the old entry must not be deleted either — this is "
                         "an update, not a move")
        self.assertTrue(result["metadataOnly"])
        self.assertEqual(result["id"], "e1")

    def test_a_new_body_with_an_id_reads_the_identity_it_was_not_sent(self):
        # Production hit the create-path guard with an id in hand: the
        # metadata-only path above refuses real content, and that guard demanded
        # `name`/`timestamp` the server already had under `entryId`. Reading
        # them keeps the id (it is derived from the timestamp) and turns the
        # call into an ordinary update.
        def db_get_diary_entry(entry_id, user):
            # Sync, like the real helper: awaiting its dict return was the
            # production TypeError this suite once accepted from a stub that
            # tolerated awaitables.
            return {"id": entry_id, "name": "Standup",
                    "timestamp": "2026-11-03T09:00:00"}

        fn, recorded = self._lift(db_get_diary_entry=db_get_diary_entry)
        result = self._run(fn, recorded, content="new body",
                           entryId="id-2026-11-03T09:00:00")
        self.assertEqual([entry["name"] for entry in recorded["saved"]],
                         ["Standup"])
        self.assertEqual([entry["timestamp"] for entry in recorded["saved"]],
                         ["2026-11-03T09:00:00"])
        self.assertEqual([entry["content"] for entry in recorded["saved"]],
                         ["new body"])
        self.assertEqual(recorded["deleted"], [],
                         "the id came from the stored timestamp, so this is an "
                         "update and not a move")
        self.assertEqual(result["id"], "id-2026-11-03T09:00:00")

    def test_a_stored_blank_name_does_not_dead_end_here(self):
        # `fix_diary_entries` repairs a blank name to this same literal, so
        # using it here is the repair's spelling rather than a second one.
        def db_get_diary_entry(entry_id, user):
            # Sync, like the real helper (see the first stub's note).
            return {"id": entry_id, "name": "",
                    "timestamp": "2026-11-03T09:00:00"}

        fn, recorded = self._lift(db_get_diary_entry=db_get_diary_entry)
        self._run(fn, recorded, content="new body",
                  entryId="id-2026-11-03T09:00:00")
        self.assertEqual([entry["name"] for entry in recorded["saved"]],
                         ["Untitled Diary Entry"])

    def test_an_unknown_id_is_an_error_rather_than_a_new_entry(self):
        def db_get_diary_entry(entry_id, user):
            # Sync, like the real helper (see the first stub's note).
            return None

        fn, recorded = self._lift(db_get_diary_entry=db_get_diary_entry)
        with self.assertRaises(ValueError) as caught:
            asyncio.run(fn(content="new body", entryId="gone"))
        self.assertIn("gone", str(caught.exception))
        self.assertEqual(recorded["saved"], [],
                         "silently creating on a stale id is a second entry "
                         "nobody asked for")

    def test_the_merged_metadata_comes_back_so_the_caller_can_see_it(self):
        fn, _ = self._lift()
        result = asyncio.run(fn(content="", entryId="e1",
                                metadata={"original_file": "meeting.md"}))
        self.assertEqual(result["metadata"]["keywords"], "epam",
                         "the merged value is returned; without it the caller "
                         "cannot tell what the entry now carries")

    def test_links_can_be_changed_without_resending_the_body(self):
        """The call the client actually made, and was refused for.

        Three refusals in `mcp_tools.log`, across three days, for the same
        entry: a body the client could not afford to resend, an `entryId`, and a
        list of fact ids. The metadata-only path accepted `metadata` and nothing
        else, so "attach these facts to that entry" had no valid call -- and the
        client kept trying, three days running.

        `linked_facts` is the other thing you can change on an entry you cannot
        resend, and it is a *replacement* rather than an append, so it also
        corrects a wrong id instead of accumulating on top of it.
        """
        fn, recorded = self._lift()
        result = self._run(fn, recorded, content="", entryId="e1",
                           linked_facts=["f1", "f2"])
        self.assertEqual(recorded["mentions"],
                         [("e1", "alice", ["f1", "f2"])])
        self.assertEqual(recorded["saved"], [],
                         "db_save_diary would need the body, and the premise "
                         "is that it is not available")
        self.assertTrue(result["metadataOnly"])
        self.assertEqual(result["id"], "e1")

    def test_an_empty_fact_list_clears_the_links_and_is_not_refused(self):
        """`[]` is a value, not an absent one.

        This is the whole reason the guard is `linked_facts is None` and not
        `not linked_facts`: an empty list means "clear every link" and a
        falsy check would read it as "nothing was asked for" and refuse it,
        which is the one reading under which you cannot unlink anything.
        """
        fn, recorded = self._lift()
        result = self._run(fn, recorded, content="", entryId="e1",
                           linked_facts=[])
        self.assertEqual(recorded["mentions"], [("e1", "alice", [])])
        self.assertTrue(result["metadataOnly"])

    def test_metadata_and_links_together_change_both(self):
        fn, recorded = self._lift()
        result = self._run(fn, recorded, content="", entryId="e1",
                           metadata={"original_file": "m.md"},
                           linked_facts=["f1"])
        self.assertEqual(recorded["metadata"],
                         [("e1", "alice", {"original_file": "m.md"})])
        self.assertEqual(recorded["mentions"], [("e1", "alice", ["f1"])])
        self.assertTrue(result["metadataOnly"])

    def test_the_mentions_count_comes_back_so_the_caller_can_verify(self):
        """A write with no observable result is a write you cannot check.

        The count is the one thing that distinguishes "linked 3 facts" from
        "linked 3 of the 5 you asked for", which is what the id filter does to
        the ones that do not exist.
        """
        fn, recorded = self._lift()
        result = self._run(fn, recorded, content="", entryId="e1",
                           linked_facts=["f1", "f2", "f3"])
        # `.get` and a named message, not `result["mentions"]`: a missing key is
        # a KeyError, which reads as a broken test rather than as the return
        # value having been dropped.
        self.assertEqual(result.get("mentions"), 3,
                         msg="the response must report how many links were written")

    def test_whitespace_counts_as_empty(self):
        fn, recorded = self._lift()
        asyncio.run(fn(content="   \n\t ", entryId="e1", metadata={"a": 1}))
        self.assertEqual(len(recorded["metadata"]), 1)
        self.assertEqual(recorded["saved"], [])

    def test_an_empty_body_with_no_id_is_refused(self):
        fn, recorded = self._lift()
        with self.assertRaises(ValueError) as ctx:
            asyncio.run(fn(content="", name="X", timestamp="2026-05-15T14:30:00",
                          metadata={"a": 1}))
        self.assertIn("entryId", str(ctx.exception),
                      "the message has to name the way out, not just the refusal")
        self.assertEqual(recorded["saved"], [])

    def test_an_empty_body_naming_nothing_at_all_is_refused(self):
        # Otherwise the condition silently means "do nothing" and returns
        # success, which reads as an update that happened.
        fn, recorded = self._lift()
        with self.assertRaises(ValueError) as ctx:
            asyncio.run(fn(content="", entryId="e1"))
        # Both payloads named in the message: the caller has to be told what
        # would have made the call valid, not just that it was not.
        message = str(ctx.exception)
        self.assertIn("metadata", message)
        self.assertIn("linked_facts", message)
        self.assertEqual(recorded["metadata"], [])
        self.assertEqual(recorded["saved"], [])
        self.assertEqual(recorded["mentions"], [],
                         "nothing may be written for a call that changes nothing")

    def test_an_unknown_id_is_reported_rather_than_created(self):
        async def missing(entry_id, user, metadata):
            return None

        fn, recorded = self._lift(db_update_diary_metadata=missing)
        with self.assertRaises(ValueError):
            asyncio.run(fn(content="", entryId="nope", metadata={"a": 1}))
        self.assertEqual(recorded["saved"], [])

    def test_a_real_body_still_takes_the_save_path(self):
        fn, recorded = self._lift()
        result = asyncio.run(fn(content="the body", name="Handover",
                                timestamp="2026-05-15T14:30:00"))
        self.assertEqual(len(recorded["saved"]), 1)
        self.assertEqual(recorded["saved"][0]["content"], "the body")
        self.assertEqual(recorded["metadata"], [])
        self.assertFalse(result.get("metadataOnly"))
        self.assertEqual(result["timestamp"], "2026-05-15T14:30:00")

    def test_a_new_entry_still_requires_a_name_and_a_timestamp(self):
        fn, recorded = self._lift()
        for label, kwargs in (("no name", {"timestamp": "2026-05-15T14:30:00"}),
                              ("no timestamp", {"name": "X"}),
                              ("neither", {})):
            with self.subTest(label):
                with self.assertRaises(ValueError):
                    asyncio.run(fn(content="body", **kwargs))
        self.assertEqual(recorded["saved"], [])

    def test_metadata_alongside_a_real_body_is_still_written(self):
        fn, recorded = self._lift()
        asyncio.run(fn(content="body", name="X", timestamp="2026-05-15T14:30:00",
                       metadata={"original_file": "a.md"}))
        self.assertEqual(recorded["saved"][0]["metadata"],
                         {"original_file": "a.md"})
        self.assertEqual(recorded["metadata"], [],
                         "a non-empty body is a save; db_save_diary writes the "
                         "metadata itself")


def _lift_scope_resolver(**stubs):
    """Lift the write-scope resolver out of client_manager.py.

    client_manager cannot be imported here (it pulls in ``common``, which needs
    the DB drivers), so the resolver is exec'd from the real source. A copied
    version would keep passing after the shipping function was broken, which is
    the whole reason for lifting rather than transcribing.
    """
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src/mem_mcp/domain/client_manager.py")
    with open(path, "r", encoding="utf-8") as handle:
        source = handle.read()
    tree = ast.parse(source)
    namespace = {
        "asyncio": asyncio, "json": json, "re": re, "Optional": Optional,
        "plan_search_scope": plan_search_scope,
        "load_prompt": load_prompt,
        "get_llm_response": stubs.pop("get_llm_response", None),
        "logger": stubs.pop("logger", None),
        "db_list_clients": stubs.pop("db_list_clients", None),
    }
    for name, value in stubs.items():
        namespace[name] = value
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "_SCOPE_MATCH_SYSTEM"
                for t in node.targets):
            exec(compile(ast.get_source_segment(source, node),
                         "client_manager.py:_SCOPE_MATCH_SYSTEM", "exec"), namespace)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in (
                "_scope_match_payload", "_llm_pick_scope_name", "resolve_write_scope"):
            exec(compile(ast.get_source_segment(source, node),
                         "client_manager.py:" + node.name, "exec"), namespace)
    return namespace


class _ScopeClients:
    """The ``db_list_clients`` shape, with a call counter."""

    def __init__(self, clients):
        self.clients = clients
        self.calls = 0

    def __call__(self, user_id):
        self.calls += 1
        return self.clients


class _FakeLLM:
    """Answers the scope-match prompt with a canned ``{"match": ...}``."""

    def __init__(self, answer, fail=False):
        self.answer = answer
        self.fail = fail
        self.prompts = []

    async def __call__(self, prompt, system="", model="", **kw):
        self.prompts.append((prompt, system))
        if self.fail:
            raise RuntimeError("ollama is down")
        return json.dumps({"match": self.answer})


class WriteScopeResolutionTests(unittest.TestCase):
    """A write must land on a node that already exists.

    The old path resolved a near-miss by *creating* it, which is worse than no
    scope at all: the vault then holds two clients that both match a client
    filter, the counts disagree, and neither is the node the other queries
    resolve to. A duplicate is also unrecoverable by the reclassify, because the
    classifier only ever picks from existing names — so the near-miss copy is
    never the one it links to and never gets a second look.
    """

    CLIENTS = [
        {"id": "c-epam", "name": "EPAM", "contexts": [
            {"id": "x-ppc", "name": "PPC"}, {"id": "x-mbag", "name": "MBAG"}]},
        {"id": "c-db", "name": "Deutsche Bank (DB)", "contexts": [
            {"id": "x-ai", "name": "DB AI Adoption"}]},
        {"id": "c-sap", "name": "SAP SE", "contexts": []},
    ]

    def _resolver(self, clients=None, llm=None):
        clients = _ScopeClients(clients if clients is not None else self.CLIENTS)
        llm = llm or _FakeLLM(None)
        ns = _lift_scope_resolver(db_list_clients=clients, get_llm_response=llm,
                                   logger=_NullLogger())
        return ns["resolve_write_scope"], clients, llm

    def test_an_exact_match_needs_no_llm(self):
        resolve, clients, llm = self._resolver()
        out = asyncio.run(resolve("EPAM", "PPC", "alice"))
        self.assertEqual(out["clientId"], "c-epam")
        self.assertEqual(out["clientName"], "EPAM")
        self.assertEqual(out["contextId"], "x-ppc")
        self.assertEqual(out["contextName"], "PPC")
        self.assertEqual(llm.prompts, [], "an exact match must not cost an LLM call")

    def test_case_and_whitespace_do_not_matter(self):
        resolve, _, llm = self._resolver()
        out = asyncio.run(resolve("  epam ", "ppc", "alice"))
        self.assertEqual(out["clientId"], "c-epam")
        self.assertEqual(out["contextId"], "x-ppc")
        self.assertEqual(llm.prompts, [])

    def test_a_declared_abbreviation_resolves_without_the_llm(self):
        resolve, _, llm = self._resolver()
        out = asyncio.run(resolve("DB", "DB AI Adoption", "alice"))
        self.assertEqual(out["clientName"], "Deutsche Bank (DB)")
        self.assertEqual(out["contextName"], "DB AI Adoption")
        self.assertEqual(llm.prompts, [])

    def test_a_near_miss_is_approximated_to_an_existing_name(self):
        llm = _FakeLLM("EPAM")
        resolve, _, _ = self._resolver(llm=llm)
        out = asyncio.run(resolve("EPAM Systems", None, "alice"))
        self.assertEqual(out["clientName"], "EPAM")
        self.assertEqual(out["clientId"], "c-epam")

    def test_the_llm_may_only_echo_a_name_that_already_exists(self):
        # The whole point of routing through the model is to pick among existing
        # names. An answer outside the set is a new reference, so it is
        # discarded rather than written.
        llm = _FakeLLM("EPAM Systems")
        resolve, _, _ = self._resolver(llm=llm)
        with self.assertRaises(ValueError) as ctx:
            asyncio.run(resolve("EPAM Systems", None, "alice"))
        self.assertIn("EPAM", str(ctx.exception))

    def test_an_unmatched_name_is_an_error_naming_the_candidates(self):
        llm = _FakeLLM(None)
        resolve, _, _ = self._resolver(llm=llm)
        with self.assertRaises(ValueError) as ctx:
            asyncio.run(resolve("Acme Corp", None, "alice"))
        message = str(ctx.exception)
        self.assertIn("Acme Corp", message)
        self.assertIn("EPAM", message, "the error must say what the caller could have meant")

    def test_a_failing_llm_is_an_error_not_a_new_node(self):
        llm = _FakeLLM(None, fail=True)
        resolve, _, _ = self._resolver(llm=llm)
        with self.assertRaises(ValueError):
            asyncio.run(resolve("EPAM Systems", None, "alice"))

    def test_a_project_of_another_client_is_not_this_clients_project(self):
        # SAP SE has no projects, so "PPC" is not offered to the LLM at all —
        # it is EPAM's project, and pairing it with SAP is the cross-client
        # guess the classifier is already documented as making.
        resolve, _, llm = self._resolver()
        with self.assertRaises(ValueError) as ctx:
            asyncio.run(resolve("SAP SE", "PPC", "alice"))
        self.assertIn("SAP SE", str(ctx.exception))
        self.assertEqual(llm.prompts, [],
                         "an empty candidate list must not reach the model")

    def test_the_llm_is_only_offered_that_clients_own_projects(self):
        llm = _FakeLLM("PPC")
        resolve, _, _ = self._resolver(llm=llm)
        out = asyncio.run(resolve("EPAM", "DB AI Adoption", "alice"))
        self.assertEqual(out["contextName"], "PPC")
        prompt = llm.prompts[0][0]
        payload = json.loads(prompt)
        self.assertEqual(payload["candidates"], ["PPC", "MBAG"],
                         "a project of another client must not be offered as a candidate")

    def test_a_context_given_alone_reports_the_client_it_belongs_to(self):
        # plan_search_scope falls back to every project when no client was asked
        # for, so the owning client has to be recovered from the project's
        # presence — otherwise the entry is filed under a project no client
        # filter will ever find.
        resolve, _, llm = self._resolver()
        out = asyncio.run(resolve(None, "PPC", "alice"))
        self.assertEqual(out["contextId"], "x-ppc")
        self.assertEqual(out["contextName"], "PPC")
        self.assertEqual(out["clientId"], "c-epam")
        self.assertEqual(out["clientName"], "EPAM")
        self.assertEqual(llm.prompts, [])

    def test_a_context_given_alone_and_unmatched_is_an_error(self):
        llm = _FakeLLM(None)
        resolve, _, _ = self._resolver(llm=llm)
        with self.assertRaises(ValueError) as ctx:
            asyncio.run(resolve(None, "GRC", "alice"))
        self.assertIn("client", str(ctx.exception).lower())

    def test_nothing_asked_for_costs_nothing(self):
        resolve, clients, llm = self._resolver()
        out = asyncio.run(resolve(None, None, "alice"))
        self.assertEqual(out, {"clientId": None, "clientName": None,
                               "contextId": None, "contextName": None})
        self.assertEqual(clients.calls, 0)
        self.assertEqual(llm.prompts, [])

    def test_no_create_is_reachable_from_the_resolver(self):
        # The property that matters is not "the happy path works" but "there is
        # no path at all to a new node". Asserted on the lifted source, because
        # a call to db_create_client would be invisible in the return value.
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src/mem_mcp/domain/client_manager.py")
        with open(path, "r", encoding="utf-8") as handle:
            source = handle.read()
        tree = ast.parse(source)
        node = next(n for n in tree.body
                    if isinstance(n, ast.AsyncFunctionDef) and n.name == "resolve_write_scope")
        segment = ast.get_source_segment(source, node)
        self.assertNotIn("db_create_client", segment)
        self.assertNotIn("db_create_context", segment)
        self.assertNotIn("db_resolve_client", segment,
                         "the resolver reads the client list once and picks from it")


class _NullLogger:
    def __getattr__(self, _name):
        return lambda *a, **kw: None


class DedupToolDescriptionTests(unittest.TestCase):
    """The three dedup tools' descriptions, which are the only ones that bite.

    `find_duplicates`, `suggest_merge` and `merge_facts` were **never called in
    1,176 logged MCP calls.** Not once, in thirteen days, while the shell that
    documents them -- the `memory-deduplication` prompt and the skill markdown
    -- was invoked once. An MCP prompt only reaches the model if the client
    pulls it, so the only text guaranteed to be in context is the tool list, and
    these were the three worst-written entries on it.

    That matters because two of them *understated what the tool does*, which is
    worse than being terse: `find_duplicates` described itself as "comparing
    embeddings similarity ranking" -- grammatically broken, and wrong, since the
    tool filters to compatible client/context scope and blends name, alias and
    email evidence. A model told "embeddings ranking" will distrust it for a
    scope-aware job and pick a different route.

    So these pin the facts a model needs in order to *use* the tools, not
    properties of their code. A source assertion would pass on the old text;
    these fail on the absence of the claim.
    """

    @classmethod
    def setUpClass(cls):
        with open(MCP_TOOLS, "r", encoding="utf-8") as handle:
            tree = ast.parse(handle.read())
        cls.docs = {}
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                cls.docs[node.name] = ast.get_docstring(node) or ""

    def _assert_says(self, tool, *phrases):
        # Whitespace-collapsed, because the sentence is the claim and the line
        # break is not. Asserting on the wrapped form would fail the day
        # somebody reflows a paragraph, and passing on a reflow says nothing.
        doc = " ".join(self.docs.get(tool, "").split())
        for phrase in phrases:
            self.assertIn(" ".join(phrase.split()), doc,
                          msg="%s must say %r — a model reading only the tool "
                              "list has no other way to learn it" % (tool, phrase))


    def test_find_duplicates_says_it_is_scope_aware(self):
        """The fact that makes it safe, which the old text denied.

        Without this a model has no reason to check scope before merging, and
        two records called "Tim" under different clients look like duplicates.
        """
        self._assert_says(
            "find_duplicates",
            "NOT a plain cosine scan",
            "filtered to **compatible client and project scope** first",
            "same person or project name can legitimately exist under "
            "different clients",
            "never a finished merge",
        )

    def test_suggest_merge_says_the_caller_decides(self):
        """It reads; it does not choose. The dangerous ambiguity is silence.

        A tool described as "analyze this cluster" without saying who decides
        invites the model to treat the suggestion as the answer, which is how a
        wrong master gets written.
        """
        self._assert_says("suggest_merge", "does **not** choose the master",
                          "suggested_master_id")

    def test_merge_facts_says_it_destroys_and_that_review_precedes_it(self):
        """The destructive step must say so, and say what precedes it.

        "Irreversible" alone would be the honest half; naming the two tools that
        come first is the useful half, because a model that knows the merge
        cannot be undone but has no recalled route to review will merge anyway.
        """
        self._assert_says("merge_facts", "**Irreversible.**",
                          "run `find_duplicates` then `suggest_merge` first")

    def test_all_three_point_at_the_next_step_in_the_workflow(self):
        """A tool that does not name its successor is a dead end.

        The old `find_duplicates` never mentioned `suggest_merge` or
        `merge_facts`, so the workflow was undiscoverable from the tool list
        even though the whole chain was deployed and working.
        """
        self._assert_says("find_duplicates", "suggest_merge", "merge_facts")
        self._assert_says("suggest_merge", "merge_facts", "find_duplicates")

    def test_none_of_the_three_reads_as_a_plain_embedding_scan(self):
        """The specific phrase that cost the old description its credibility."""
        doc = self.docs.get("find_duplicates", "")
        self.assertNotIn("embeddings similarity ranking", doc,
                         msg="that phrasing both misdescribes the tool and "
                             "reads as an unedited first draft")


class DiaryGetEntryCallSiteTests(unittest.TestCase):
    """`mem.db_get_diary_entry` is sync, and the tool must not await it.

    The helper (diary_manager.py) is the diary module's one plain-sync
    function, so `await`ing the dict it returns shipped
    `TypeError: object dict can't be used in 'await' expression` -- and every
    behavioural test here slept through the defect, because its stub was
    `async` and quietly tolerated the await. A test of a helper is not a test
    of its call site; the call site is pinned twice, once by shape and once
    by being driven through a stub with the real (sync) shape.
    """

    def test_the_tool_does_not_await_the_sync_helper(self):
        with open(MCP_TOOLS, "r", encoding="utf-8") as handle:
            source = handle.read()
        tree = ast.parse(source)
        target = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "diary_save_entry"
        )
        segment = ast.get_source_segment(source, target)
        self.assertNotIn("await mem.db_get_diary_entry", segment,
                         msg="db_get_diary_entry is the one sync diary "
                             "helper; awaiting its dict return is the "
                             "TypeError that shipped")

    def test_the_call_site_drives_a_real_sync_helper(self):
        saved = []

        def db_get_diary_entry(entry_id, user):
            # The real helper's shape: plain sync, plain dict.
            return {"id": entry_id, "name": "Standup",
                    "timestamp": "2026-11-03T09:00:00"}

        async def db_save_diary(content, user, timestamp, name, **kw):
            saved.append((name, timestamp))
            return timestamp

        mem = type(sys)("mem")
        mem._current_user_value = "alice"
        mem._diary_id = lambda user, ts: f"id-{ts}"
        mem.db_get_diary_entry = db_get_diary_entry
        mem.db_save_diary = db_save_diary
        fn = _lift_tool("diary_save_entry", {
            "mem": mem,
            "_current_user": lambda: "alice",
            "Optional": typing.Optional,
        })
        result = asyncio.run(fn(content="new body",
                                entryId="id-2026-11-03T09:00:00"))
        self.assertEqual(
            saved, [("Standup", "2026-11-03T09:00:00")],
            msg="the fill-in path must read the stored identity fields "
                "through the sync helper and save the filled values")
        self.assertEqual(result["id"], "id-2026-11-03T09:00:00")


class DiarySaveScopeRoutingTests(unittest.TestCase):
    """The tool must go through the resolver, and only the resolver.

    `WriteScopeResolutionTests` proves the resolver behaves; this class proves
    the *tool calls it*. A helper tested in isolation is not a test of its call
    site — the old create-on-miss path lived one line away from a perfectly
    green resolver test.
    """

    def _lift(self, scope_result=None, scope_error=None, creates=None):
        recorded = {"saved": [], "scope": [], "creates": creates if creates is not None else []}

        async def resolve_write_scope(client, context, user):
            recorded["scope"].append((client, context, user))
            if scope_error is not None:
                raise ValueError(scope_error)
            return scope_result or {"clientId": None, "clientName": None,
                                    "contextId": None, "contextName": None}

        async def db_save_diary(content, user, timestamp, name, **kw):
            recorded["saved"].append({"client_id": kw.get("client_id"),
                                      "context_id": kw.get("context_id")})
            return timestamp

        mem = type(sys)("mem")
        mem._current_user_value = "alice"
        mem._diary_id = lambda user, ts: f"id-{ts}"
        mem.resolve_write_scope = resolve_write_scope
        mem.db_save_diary = db_save_diary
        for name in ("db_create_client", "db_create_context",
                     "db_resolve_client", "db_resolve_context"):
            async def never(*a, _n=name, **k):
                recorded["creates"].append(_n)
                return "should-not-run"
            setattr(mem, name, never)

        fn = _lift_tool("diary_save_entry", {"mem": mem, "_current_user": lambda: "alice",
                                             "Optional": typing.Optional})
        return fn, recorded

    def test_the_tool_resolves_through_the_resolver_not_by_creating(self):
        fn, recorded = self._lift(
            scope_result={"clientId": "c-epam", "clientName": "EPAM",
                          "contextId": "x-ppc", "contextName": "PPC"})
        result = asyncio.run(fn(content="body", name="X",
                                timestamp="2026-05-15T14:30:00",
                                client="EPAM", context="PPC"))
        self.assertEqual(recorded["scope"], [("EPAM", "PPC", "alice")])
        self.assertEqual(recorded["saved"][0]["client_id"], "c-epam")
        self.assertEqual(recorded["saved"][0]["context_id"], "x-ppc")
        self.assertEqual(recorded["creates"], [],
                         "no create-on-miss function may be reachable from the tool")
        self.assertEqual(result["client"], "EPAM",
                         "the response reports the stored spelling so the caller "
                         "can see what the entry was filed under")
        self.assertEqual(result["context"], "PPC")

    def test_a_match_failure_aborts_before_anything_is_written(self):
        fn, recorded = self._lift(scope_error="client 'Acme' does not match")
        with self.assertRaises(ValueError) as ctx:
            asyncio.run(fn(content="body", name="X",
                           timestamp="2026-05-15T14:30:00", client="Acme"))
        self.assertIn("Acme", str(ctx.exception))
        self.assertEqual(recorded["saved"], [],
                         "the entry must not be written when scope matching failed")
        self.assertEqual(recorded["creates"], [])

    def test_no_scope_asked_for_skips_the_resolver_entirely(self):
        fn, recorded = self._lift()
        result = asyncio.run(fn(content="body", name="X",
                                timestamp="2026-05-15T14:30:00"))
        self.assertEqual(recorded["scope"], [])
        self.assertEqual(recorded["saved"][0]["client_id"], None)
        self.assertIsNone(result["client"])
        self.assertIsNone(result["context"])

    def test_the_tool_source_no_longer_creates_scope_nodes(self):
        with open(MCP_TOOLS, "r", encoding="utf-8") as handle:
            source = handle.read()
        tree = ast.parse(source)
        node = next(n for n in tree.body
                    if isinstance(n, ast.AsyncFunctionDef) and n.name == "diary_save_entry")
        segment = ast.get_source_segment(source, node)
        for call in ("db_create_client", "db_create_context",
                     "db_resolve_client", "db_resolve_context"):
            self.assertNotIn(call, segment,
                             f"{call} is the create/lookup path replaced by resolve_write_scope")
        self.assertIn("resolve_write_scope", segment)

class DiaryCreateScopeClassificationTests(unittest.TestCase):
    """Classification on create: the save path must not leave scope to boot.

    ``db_save_diary`` never classified -- it linked only caller-supplied
    ``client_id``/``context_id`` -- so a GUI-created entry (whose form sends
    no scope at all) stayed unclassified until the next restart's backfill.
    ``_classify_new_diary_scope`` is the create-time pass: read the freshly
    committed entry back, run the same ``_classify_and_link_diary`` the
    backfill and single-item reclassify use, and sync just its Qdrant
    payload. Lifted and called against stubs, because the call-site source
    pins in this file cannot see whether the helper fetches the committed
    row or classifies the in-memory text.
    """

    def _session(self, rows):
        outer = self

        class _S:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def run(self, query, **kw):
                outer.query = query
                outer.params = kw
                return [dict(r) for r in rows]

        return _S()

    def _driver(self, rows):
        session = self._session(rows)
        return types.SimpleNamespace(session=lambda: session)

    def _lift_helper(self, classify_result=True, clients=None, enabled=True):
        self.calls = []
        calls = self.calls

        async def _classify(item, clients_, user_id, sem, driver, sig, snapshot):
            calls.append(("classify", item, clients_, user_id, sig, snapshot))
            return classify_result

        async def _backfill(user_id, driver, qdrant, only_ids=None):
            calls.append(("backfill", user_id, only_ids))

        async def _publish(user_id, event, payload):
            calls.append(("publish", user_id, event, payload))

        return _lift(
            "_classify_new_diary_scope",
            asyncio=asyncio,
            SCOPE_BACKFILL_ENABLED=enabled,
            db_list_clients=lambda uid: (clients if clients is not None
                                         else [{"id": "c1", "name": "EPAM"}]),
            _scope_signature=lambda clients_: "sig1",
            _capture_scope_snapshot=lambda uid, drv: {"snap": uid},
            _classify_and_link_diary=_classify,
            _backfill_qdrant=_backfill,
            publish_db_event=_publish,
            logger=_Recorder(),
        )

    def test_classifies_the_committed_row_and_syncs_its_payload(self):
        helper = self._lift_helper()
        row = {"id": "d1", "name": "Meeting", "content": "EPAM PPC sync",
               "keywords": []}
        driver = self._driver([row])
        linked = asyncio.run(helper("d1", "gpapp", driver, object()))
        self.assertTrue(linked)
        kinds = [c[0] for c in self.calls]
        self.assertEqual(kinds, ["classify", "backfill", "publish"])
        _k, item, _clients, user_id, sig, snapshot = self.calls[0]
        self.assertEqual(item["id"], "d1")
        self.assertEqual(user_id, "gpapp")
        self.assertEqual(sig, "sig1")
        self.assertEqual(snapshot, {"snap": "gpapp"})
        self.assertEqual(self.calls[1][2], {"d1"},
                         msg="only this entry's payload changed")
        self.assertEqual(self.params.get("id"), "d1")

    def test_no_clients_means_no_classification(self):
        helper = self._lift_helper(clients=[])
        driver = self._driver([{"id": "d1"}])
        self.assertFalse(asyncio.run(helper("d1", "gpapp", driver, object())))
        self.assertEqual(self.calls, [])

    def test_disabled_backfill_means_no_classification(self):
        helper = self._lift_helper(enabled=False)
        driver = self._driver([{"id": "d1"}])
        self.assertFalse(asyncio.run(helper("d1", "gpapp", driver, object())))
        self.assertEqual(self.calls, [])

    def test_a_missing_row_classifies_nothing(self):
        helper = self._lift_helper()
        driver = self._driver([])
        self.assertFalse(asyncio.run(helper("gone", "gpapp", driver, object())))
        self.assertEqual(self.calls, [])

    def test_an_already_scoped_entry_is_left_alone(self):
        """``db_save_diary`` is also the reprocess/rewrite path, not only
        create. Re-saving an entry that already has scope -- auto-classified,
        caller-specified, or human-set -- must not have a guess pile links
        onto it; only unlinked, non-manual entries are classified."""
        helper = self._lift_helper()
        base = {"id": "d1", "name": "x", "content": "EPAM", "keywords": []}
        for marker in ({"scope_count": 1}, {"scope_manual": True}):
            with self.subTest(marker=marker):
                self.calls.clear()
                driver = self._driver([{**base, **marker}])
                self.assertFalse(asyncio.run(helper("d1", "gpapp", driver, object())))
                self.assertEqual(self.calls, [])

    def test_an_unscoped_entry_with_no_markers_is_classified(self):
        helper = self._lift_helper()
        driver = self._driver([{"id": "d1", "name": "x", "content": "EPAM",
                                "keywords": [], "scope_count": 0,
                                "scope_manual": False}])
        self.assertTrue(asyncio.run(helper("d1", "gpapp", driver, object())))

    def test_db_save_diary_classifies_only_without_explicit_scope(self):
        """The call site: after the fan-out, guarded on no explicit scope.

        Explicit client/context is the user's answer and is stamped manual;
        re-deriving it would override a human with a guess. The guard is
        asserted on the shipped source because db_save_diary itself is not
        liftable (it is pinned that way elsewhere in this file).
        """
        _src, _tree, _target, segment = _segment("db_save_diary")
        self.assertIn("_classify_new_diary_scope(doc_id, user_id, neo4j_driver, qdrant)",
                      segment)
        guard = segment.index("if not client_id and not context_id:")
        fanout = segment.index("_timed_fanout(\"people\"")
        self.assertLess(fanout, guard,
                        msg="classification runs after people linking so the "
                            "fast MENTIONS path can see the edges")


# ---------------------------------------------------------------------------
# Structured output: each extraction call site sends its JSON schema
# ---------------------------------------------------------------------------
_EXPECTED_KEYWORDS_SCHEMA = {
    "type": "object",
    "properties": {"keywords": {"type": "array", "items": {"type": "string"}}},
    "required": ["keywords"],
    "additionalProperties": False,
}
_EXPECTED_PEOPLE_SCHEMA = {"type": "array", "items": {"type": "string"}}
_EXPECTED_BIND_SCHEMA = {
    "type": "object",
    "properties": {"matches": {"type": "array", "items": {
        "type": "object",
        "properties": {"fact_id": {"type": "string"},
                       "confidence": {"type": "number"}},
        "required": ["fact_id", "confidence"],
        "additionalProperties": False}}},
    "required": ["matches"],
    "additionalProperties": False,
}


class FormatWiringTests(unittest.TestCase):
    """Pin the call sites, not just the helper: a schema constant that exists
    but is never passed changes nothing in production. Each lifted helper is
    driven with a capturing fake so the assertion is on what was sent."""

    def test_keywords_window_sends_the_keywords_schema(self):
        calls = []

        async def llm(prompt, **kw):
            calls.append(kw)
            return '{"keywords": ["Alpha"]}'

        fn = _lift(
            "_extract_keywords_for_window",
            get_llm_response=llm,
            _KEYWORD_EXTRACT_TASK="task",
            _EXTRACT_PREAMBLE="system",
            TINY_MODEL="extract-model",
            TINY_LLM_URL="http://test-ollama",
            KEYWORD_JSON_SCHEMA=_EXPECTED_KEYWORDS_SCHEMA,
            _clean_keywords=_lift("_clean_keywords"),
            logger=_Recorder(),
        )
        self.assertEqual(asyncio.run(fn("window text", "lbl")), ["alpha"])
        self.assertEqual(calls[0].get("format"), _EXPECTED_KEYWORDS_SCHEMA)

    def test_people_window_sends_the_people_schema(self):
        calls = []

        async def llm(prompt, **kw):
            calls.append(kw)
            return '["Anna Weber"]'

        fn = _lift(
            "_extract_names_for_window",
            get_extraction_response=llm,
            _PEOPLE_EXTRACT_TASK="task",
            _EXTRACT_PREAMBLE="system",
            TINY_MODEL="extract-model",
            TINY_LLM_URL="http://test-ollama",
            PEOPLE_EXTRACT_MAX_TOKENS=800,
            PEOPLE_JSON_SCHEMA=_EXPECTED_PEOPLE_SCHEMA,
            parse_people_name_array=parse_people_name_array,
            clean_extracted_people_names=lambda names: list(dict.fromkeys(names)),
            logger=_Recorder(),
        )
        self.assertEqual(asyncio.run(fn("window text", "lbl")), ["Anna Weber"])
        self.assertEqual(calls[0].get("format"), _EXPECTED_PEOPLE_SCHEMA)

    def test_bind_sends_the_bind_schema_on_the_judgement_model(self):
        calls = []

        async def llm(prompt, **kw):
            calls.append(kw)
            return '{"matches": []}'

        fn = _lift(
            "_bind_people_llm",
            get_extraction_response=llm,
            PEOPLE_BIND_JSON_SCHEMA=_EXPECTED_BIND_SCHEMA,
            SMALL_MODEL="judgement-model",
            SMALL_LLM_URL="http://test-ollama",
        )
        asyncio.run(fn("prompt", system="system", num_predict=300))
        self.assertEqual(calls[0].get("format"), _EXPECTED_BIND_SCHEMA)
        self.assertEqual(calls[0].get("model"), "judgement-model")


class ScopeEvidenceLoggingTests(unittest.TestCase):
    """A failed scope-evidence read must be visible at production log level.

    ``_capture_scope_snapshot`` exists so reclassification sees the scope the
    graph had before the run cleared it. Its failure used to be DEBUG, and
    production runs at WARNING, so a driver error was indistinguishable from an
    empty graph: the links were cleared, no evidence was captured, and nothing
    was written down. The enrichers and the stamp have the same failure shape.
    """

    MODULE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                          "src/mem_mcp/domain/migrate_client_context.py")

    class _BoomDriver:
        def session(self):
            raise RuntimeError("neo4j is down")

    def _lift(self, name, recorder, **overrides):
        with open(self.MODULE, "r", encoding="utf-8") as handle:
            source = handle.read()
        target = next(
            node for node in ast.walk(ast.parse(source))
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == name
        )
        namespace = {
            "logger": recorder,
            "_snippet": lambda text, limit=80: (text or "")[:limit],
            "_scope_tag": lambda is_person, client_name: f" [{client_name}]",
        }
        namespace.update(overrides)
        exec(ast.get_source_segment(source, target), namespace)  # noqa: S102
        return namespace[name]

    def test_a_snapshot_failure_is_a_warning_not_debug(self):
        rec = _Recorder()
        fn = self._lift("_capture_scope_snapshot", rec)
        self.assertEqual(fn("alice", self._BoomDriver()), {})
        self.assertTrue(rec.warnings, "a failed evidence snapshot was silent")
        self.assertEqual(rec.debugs, [])

    def test_a_neighbor_fetch_failure_is_a_warning(self):
        rec = _Recorder()
        fn = self._lift("_enriched_fact_text", rec)
        fn({"id": "f1", "text": "body"}, self._BoomDriver(), "alice")
        self.assertTrue(rec.warnings, "a failed RELATED fetch was silent")

    def test_a_mentions_fetch_failure_is_a_warning(self):
        rec = _Recorder()
        fn = self._lift("_enriched_diary_text", rec)
        fn({"id": "d1", "content": "body"}, self._BoomDriver(), "alice")
        self.assertTrue(rec.warnings, "a failed MENTIONS fetch was silent")

    def test_a_stamp_failure_is_a_warning(self):
        rec = _Recorder()
        fn = self._lift("_stamp_scope_checked", rec)
        fn("f1", "Fact", "alice", self._BoomDriver(), "sig")
        self.assertTrue(rec.warnings, "a failed scope stamp was silent")


class FactMetadataLoggingTests(unittest.TestCase):
    """An unparseable stored metadata blob must not vanish without a record.

    ``db_update_memory`` reads the old payload's metadata string and, on a
    parse error, replaced it with ``{}``: the caller's new keys survived and
    every old key was dropped silently. The function needs the DB drivers, so
    the handler itself is pinned in the AST.
    """

    FACT_MANAGER = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "src/mem_mcp/domain/fact_manager.py")

    def test_the_metadata_parse_handler_warns(self):
        with open(self.FACT_MANAGER, "r", encoding="utf-8") as handle:
            source = handle.read()
        target = next(
            node for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "db_update_memory"
        )
        handler_nodes = []
        for node in ast.walk(target):
            if isinstance(node, ast.Try) and "json.loads(current_meta)" in (
                    ast.get_source_segment(source, node) or ""):
                for handler in node.handlers:
                    handler_nodes.extend(ast.walk(handler))
        self.assertTrue(handler_nodes, "the metadata parse handler is gone")
        warned = any(
            isinstance(n, ast.Call)
            and isinstance(n.func, ast.Attribute) and n.func.attr == "warning"
            and isinstance(n.func.value, ast.Name) and n.func.value.id == "logger"
            for n in handler_nodes
        )
        self.assertTrue(
            warned,
            "metadata that failed to parse is dropped with no WARNING; the old "
            "keys disappear and nothing says so",
        )


if __name__ == "__main__":
    unittest.main()
