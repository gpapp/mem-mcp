"""Tests for the Ollama chat path (`get_llm_response`).

Why these exist
---------------
A reclassify returned 503 and was read as "out of memory loading the model". It
was neither: `get_llm_response` had a hardcoded `httpx.AsyncClient(timeout=60.0)`
and no exception handling at all, so a chat that took longer than 60s raised a
bare `httpx.ReadTimeout` and wrote *nothing*. The log showed the request line,
then a 60.07s gap, then the next request — which is the timeout firing, with no
record of it. Meanwhile `gui.py` converted every `RuntimeError` into a 503
without logging the `detail`, so the real reason reached neither the log file
nor stdout.

The tests below are behavioural, not source-shape checks, because the defect
was the *absence* of a log line. A source assertion can only confirm a string is
present; here the fake client actually raises, and the assertion is that the
failure is recorded and that the message reaches the caller.

`common.py` cannot be imported without the DB drivers, so the real function is
lifted out with `ast.get_source_segment` and exec'd against stubs — this tests
the shipping code, not a copy of it.
"""

import ast
import asyncio
import json
import os
import re
import unittest

import source_lookup

COMMON_PY = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src/mem_mcp/core/common.py")
GUI_PY = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src/mem_mcp/api/gui.py")

_FUNCTION = "get_llm_response"
_HELPERS = ("_llm_excerpt", "_ollama_timing", "_ollama_failure_hint", "log_llm_stats",
            "_opt_float", "_opt_int", "_model_sampling_defaults",
            "_normalize_reasoning_effort", "_llm_directive_sampling",
            "estimate_llm_tokens", "plan_llm_tier", "next_llm_tier",
            "_llm_tier_route", "_llm_tier_of_model")
_ASSIGNMENTS = (
    "LLM_TIMEOUT", "LLM_CONNECT_TIMEOUT", "SEARCH_LLM_TIMEOUT", "LLM_LOG_CHARS",
    "LLM_DIRECTIVE_TIERS", "LLM_DIRECTIVE_TINY_MAX_TOKENS",
    "LLM_DIRECTIVE_LARGE_MIN_TOKENS", "LLM_DIRECTIVE_CHARS_PER_TOKEN",
    "LLM_DIRECTIVE_SAMPLING",
    "TINY_LLM_URL", "SMALL_LLM_URL", "LARGE_LLM_URL",
    "TINY_PROVIDER", "SMALL_PROVIDER", "LARGE_PROVIDER",
    "TINY_API_KEY", "SMALL_API_KEY", "LARGE_API_KEY",
    "LARGE_TEMPERATURE", "LARGE_TOP_P", "LARGE_MAX_TOKENS",
    "LARGE_REASONING_EFFORT", "LLM_KEEP_ALIVE",
)


# ---------------------------------------------------------------------------
# Stubs
# ---------------------------------------------------------------------------
class FakeTimeout:
    """httpx.Timeout is a value object; the real one is not importable here."""

    def __init__(self, read, connect=None):
        self.read = read
        self.connect = connect

    def __repr__(self):
        return f"Timeout(read={self.read!r}, connect={self.connect!r})"


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=None, is_error=False):
        self.status_code = status_code
        self._payload = payload
        self._text = text
        self._is_error = is_error

    @property
    def text(self):
        if self._text is not None:
            return self._text
        import json as _json
        return _json.dumps(self._payload or {})

    @property
    def is_error(self):
        return self._is_error

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class FakeTimeoutException(Exception):
    """Stands in for httpx.TimeoutException; the code only catches by name."""


class FakeHTTPError(Exception):
    """Stands in for httpx.HTTPError, the base of TimeoutException."""


class Recorder:
    def __init__(self):
        self.posts = []
        self.client_timeouts = []
        self.warnings = []
        self.errors = []
        self.infos = []
        self.stats = []
        # What /api/show returns; empty by default (a model with no
        # author-recommended sampling, so the greedy fallback applies).
        self.model_info = {}


class FakeLogger:
    def __init__(self, rec):
        self._rec = rec

    def warning(self, msg, *a, **kw):
        self._rec.warnings.append(str(msg))

    def error(self, msg, *a, **kw):
        self._rec.errors.append(str(msg))

    def info(self, msg, *a, **kw):
        self._rec.infos.append(str(msg))

    def debug(self, msg, *a, **kw):
        pass


class FakeStatsLogger:
    """The dedicated always-on LLM stats logger, kept separate from `logger`.

    Separate on purpose: if production wrote stats through `logger`, a
    LOG_LEVEL=WARNING deployment (the documented production level) would drop
    them, and a test that reused FakeLogger could not tell the two apart.
    """

    def __init__(self, rec):
        self._rec = rec

    def info(self, msg, *a, **kw):
        self._rec.stats.append(str(msg) % a if a else str(msg))


def _load(recorder, responder, extra=(), **overrides):
    """Exec the real get_llm_response against stubs. Returns a namespace."""
    with open(COMMON_PY, "r", encoding="utf-8") as handle:
        source = handle.read()
    tree = ast.parse(source)

    chunks = []
    found = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and (
            node.name == _FUNCTION or node.name in _HELPERS or node.name in extra
        ):
            chunks.append(ast.get_source_segment(source, node))
            found.add(node.name)
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(
                isinstance(t, ast.Name) and (t.id in _ASSIGNMENTS or t.id in extra)
                for t in targets
            ):
                chunks.append(ast.get_source_segment(source, node))
                for t in targets:
                    if isinstance(t, ast.Name):
                        found.add(t.id)
    if _FUNCTION not in found:
        raise AssertionError(f"common.py no longer defines {_FUNCTION}")
    for name in _HELPERS:
        if name not in found:
            raise AssertionError(f"common.py no longer defines {name}")
    for name in extra:
        if name not in found:
            raise AssertionError(f"common.py no longer defines {name}")

    class FakeClient:
        def __init__(self, *a, **kw):
            self._timeout = kw.get("timeout")

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, json=None, headers=None):
            if url.endswith("/api/show"):
                # Metadata probe: not a chat request, so it stays out of
                # recorder.posts (every caller indexes posts[0] as the chat)
                # and out of the timeout budget list.
                return FakeResponse(200, {"model_info": dict(recorder.model_info)})
            recorder.client_timeouts.append(self._timeout)
            recorder.posts.append((url, dict(json) if json else json))
            result = responder(url, json, len(recorder.posts))
            if isinstance(result, Exception):
                raise result
            return result

    class FakeAsyncClient:
        def __init__(self, *a, **kw):
            self._c = FakeClient(*a, **kw)

        def __aenter__(self):
            return self._c.__aenter__()

        def __aexit__(self, *exc):
            return self._c.__aexit__(*exc)

    class FakeHttpx:
        AsyncClient = FakeAsyncClient
        Timeout = FakeTimeout
        TimeoutException = FakeTimeoutException
        HTTPError = FakeHTTPError

    import time as _time

    namespace = {
        "os": os,
        "httpx": FakeHttpx,
        "logger": FakeLogger(recorder),
        "llm_stats_logger": FakeStatsLogger(recorder),
        "asyncio": asyncio,
        "json": json,
        "time": _time,
        "TINY_MODEL": "granite3.3:2b",
        "SMALL_MODEL": "qwen3.5:0.8b",
        "LARGE_MODEL": "qwen4-35b-a3b-compact",
        "OLLAMA_URL": "http://ollama:11434",
    }
    # Defaults are not seeded here: the lifted assignments below are real
    # `float(os.getenv(...))` calls, so they compute the shipping defaults at
    # exec time and would clobber anything passed in. Overrides go on after.
    exec("\n\n".join(chunks), namespace)
    namespace.update(overrides)
    return namespace


def _ok(content="ok", **payload):
    return lambda url, body, n: FakeResponse(
        200, {"message": {"content": content}, **payload}
    )


def _def_segment(source, name):
    """One top-level function, up to the next top-level construct.

    Slicing to the next `\\ndef ` is wrong: a function followed by the
    two-blank-line PEP8 top-level gap has no `\\ndef ` after it, so the
    slice runs to end-of-file. An `assertIn` cannot tell -- it passes on a
    segment far too long -- and only an `assertNotIn` notices, by then
    scanning the rest of the file.
    """
    start = source.find(f"def {name}(")
    if start == -1:
        return ""
    m = re.compile(r"^(?:@|def |class |async def )", re.M).search(source, start + 1)
    return source[start:m.start()] if m else source[start:]


# ---------------------------------------------------------------------------
# The defect: a timeout used to be silent
# ---------------------------------------------------------------------------
class TimeoutLoggingTests(unittest.TestCase):
    """A chat that hits its budget must leave a trace and a usable message."""

    def setUp(self):
        self.rec = Recorder()

    def test_the_timeout_log_records_the_model_prompt_budget_and_knob(self):
        """One test covers the group because all four checks read the *same*
        ERROR record: asserting them together is strictly stronger than three
        separate searches, since one surviving line cannot satisfy it, and each
        substring is still checked individually.
        """
        ns = _load(
            self.rec,
            lambda u, b, n: FakeTimeoutException("read timeout"),
            SMALL_MODEL="qwen3.5:2b",
        )
        with self.assertRaises(RuntimeError):
            asyncio.run(ns[_FUNCTION]("a " * 200))
        self.assertTrue(
            self.rec.errors, "a chat timeout wrote no ERROR line at all — this is the defect"
        )
        blob = " ".join(self.rec.errors)
        self.assertIn("qwen3.5:2b", blob)
        self.assertIn("prompt_chars", blob)
        self.assertIn("300", blob)
        self.assertIn("MEM_LLM_TIMEOUT", blob)

    def test_the_raised_error_is_a_runtime_error_naming_the_model_and_the_knob(self):
        """RuntimeError is what the API layer turns into a 503 with the detail.

        A bare httpx.ReadTimeout escaped every handler, so the user saw a 500
        with no explanation and the operator saw a log with a hole in it — so the
        exception *type* is part of what this asserts, not incidental.
        """
        ns = _load(self.rec, lambda u, b, n: FakeTimeoutException("read timeout"))
        with self.assertRaises(RuntimeError) as ctx:
            asyncio.run(ns[_FUNCTION]("x"))
        self.assertNotIsInstance(ctx.exception, FakeTimeoutException)
        detail = str(ctx.exception)
        self.assertIn("qwen3.5:0.8b", detail)
        self.assertIn("MEM_LLM_TIMEOUT", detail)


# ---------------------------------------------------------------------------
# The regression: the hardcoded 60s
# ---------------------------------------------------------------------------
class TimeoutBudgetTests(unittest.TestCase):
    def setUp(self):
        self.rec = Recorder()

    def _budget(self, **overrides):
        ns = _load(self.rec, _ok(), **overrides)
        asyncio.run(ns[_FUNCTION]("x"))
        return self.rec.client_timeouts[0]

    def test_the_read_budget_is_the_configured_or_per_call_value(self):
        """The literal that caused this was `timeout=60.0` in the source.

        One test covers the group because all three cases assert the single
        property "the read budget handed to AsyncClient", and each case carries
        its own exact expected value.
        """
        cases = (
            ("shipping default", {}, {}, 300.0),
            ("MEM_LLM_TIMEOUT override", {"LLM_TIMEOUT": 45.0}, {}, 45.0),
            # The search rewrite must not inherit the background budget.
            ("per-call timeout beats the default",
             {"LLM_TIMEOUT": 300.0}, {"timeout": 45.0}, 45.0),
        )
        for label, overrides, kwargs, expected in cases:
            with self.subTest(case=label):
                rec = Recorder()
                ns = _load(rec, _ok(), **overrides)
                asyncio.run(ns[_FUNCTION]("x", **kwargs))
                self.assertEqual(rec.client_timeouts[0].read, expected)

    def test_the_connect_budget_is_short_and_independent(self):
        """A dead Ollama must fail fast rather than burn the full read budget."""
        budget = self._budget(LLM_TIMEOUT=300.0, LLM_CONNECT_TIMEOUT=10.0)
        self.assertEqual(budget.connect, 10.0)
        self.assertLess(budget.connect, budget.read)

    def test_the_source_no_longer_hardcodes_sixty_seconds(self):
        with open(COMMON_PY, "r", encoding="utf-8") as handle:
            source = handle.read()
        tree = ast.parse(source)
        for node in tree.body:
            if getattr(node, "name", None) == _FUNCTION:
                segment = ast.get_source_segment(source, node)
                self.assertNotIn("60.0", segment, msg=(
                    f"a hardcoded 60s timeout is back in {_FUNCTION}; measured production "
                    f"had a 4420-char prompt take 46s, so a 60s cap is not a safety margin"
                ))
                return
        self.fail(f"{_FUNCTION} not found")


# ---------------------------------------------------------------------------
# The other failure modes that were also silent
# ---------------------------------------------------------------------------
class OtherFailureTests(unittest.TestCase):
    def setUp(self):
        self.rec = Recorder()

    def test_a_transport_or_status_failure_is_logged_and_names_the_reason(self):
        """One test covers the group because both are the single property "a
        failure reaching the caller also leaves an ERROR record with its
        reason". Each case keeps its own needles: what the raised message must
        carry, and which string must be in the log — Ollama's own body is the
        whole diagnostic and dropping it is what used to happen.
        """
        body = "model requires more system memory"
        cases = (
            ("transport error",
             lambda u, b, n: FakeHTTPError("connection refused"),
             ("ollama pull",), ()),
            ("http 500 with a body",
             lambda u, b, n: FakeResponse(500, text=body, is_error=True),
             ("500",), (body,)),
        )
        for label, responder, raised, logged in cases:
            with self.subTest(case=label):
                rec = Recorder()
                ns = _load(rec, responder)
                with self.assertRaises(RuntimeError) as ctx:
                    asyncio.run(ns[_FUNCTION]("x"))
                self.assertTrue(rec.errors)
                for needle in raised:
                    self.assertIn(needle, str(ctx.exception))
                for needle in logged:
                    self.assertTrue(
                        any(needle in e for e in rec.errors),
                        msg=f"{needle!r} is not in the ERROR lines: {rec.errors}",
                    )

    def test_a_body_that_is_not_a_chat_message_does_not_raise_keyerror(self):
        ns = _load(self.rec, lambda u, b, n: FakeResponse(200, text="not json"))
        with self.assertRaises(RuntimeError) as ctx:
            asyncio.run(ns[_FUNCTION]("x"))
        self.assertNotIsInstance(ctx.exception, KeyError)

    def test_an_empty_answer_is_logged_loudly_but_still_returned(self):
        """A model that loaded and produced nothing is the memory-pressure shape.

        It used to return "" in total silence, and callers fell back to the raw
        query or to no keywords, so the vault just quietly got worse. Raising
        here would break those deliberate fallbacks, so the fix is to log it.
        """
        ns = _load(self.rec, _ok(content="   "))
        result = asyncio.run(ns[_FUNCTION]("x"))
        self.assertEqual(result, "")
        self.assertTrue(
            self.rec.errors, "an empty LLM answer must be an ERROR, not silence"
        )


# ---------------------------------------------------------------------------
# The happy path still works
# ---------------------------------------------------------------------------
class HappyPathTests(unittest.TestCase):
    def setUp(self):
        self.rec = Recorder()

    def test_the_returned_answer_is_the_content_with_thinking_stripped(self):
        """One test covers the group because both cases are the single property
        "the returned string is the model's content, minus any think block",
        and each case carries its own exact expected string.
        """
        for label, content, expected in (
            ("plain content", "Deutsche Bank (DB)", "Deutsche Bank (DB)"),
            ("think block", "<think>hmm</think>  Paris  ", "Paris"),
        ):
            with self.subTest(case=label):
                rec = Recorder()
                ns = _load(rec, _ok(content))
                self.assertEqual(asyncio.run(ns[_FUNCTION]("x")), expected)

    def test_the_model_override_is_used(self):
        ns = _load(self.rec, _ok("x"))
        asyncio.run(ns[_FUNCTION]("p", model="gemma4:e2b"))
        _, body = self.rec.posts[0]
        self.assertEqual(body["model"], "gemma4:e2b")

    def test_num_predict_is_forwarded(self):
        ns = _load(self.rec, _ok("x"))
        asyncio.run(ns[_FUNCTION]("p", num_predict=80))
        _, body = self.rec.posts[0]
        self.assertEqual(body["options"]["num_predict"], 80)

    def test_sampling_options_reach_the_request_and_win_over_the_default(self):
        """The live-note rewrite needs repeat_penalty; greedy decoding of a long
        Markdown note is where Ollama aborts with "token repeat limit reached".
        A caller that names a setting has to get it, temperature included --
        silently keeping 0.0 would make a retry the same decode again.
        """
        ns = _load(self.rec, _ok("x"))
        asyncio.run(ns[_FUNCTION](
            "p", options={"temperature": 0.35, "repeat_penalty": 1.4}))
        _, body = self.rec.posts[0]
        self.assertEqual(body["options"]["temperature"], 0.35)
        self.assertEqual(body["options"]["repeat_penalty"], 1.4)

    def test_no_options_leaves_the_default_sampling_alone(self):
        ns = _load(self.rec, _ok("x"))
        asyncio.run(ns[_FUNCTION]("p"))
        _, body = self.rec.posts[0]
        self.assertEqual(body["options"], {"temperature": 0.0})
        self.assertNotIn("repeat_penalty", body["options"])

    def test_the_request_line_reports_the_budget(self):
        """So a log reader can tell a 300s wait from a 45s one."""
        ns = _load(self.rec, _ok("x"))
        asyncio.run(ns[_FUNCTION]("x", timeout=45.0))
        # The request line is routine telemetry now (INFO); the budget must
        # still be recoverable from it at that level.
        self.assertTrue(
            any("timeout_s=45" in w for w in self.rec.infos),
            msg=f"no timeout_s in the request lines: {self.rec.infos}",
        )

    def test_the_usage_counts_ride_on_the_returned_message(self):
        ns = _load(self.rec, _ok("x", prompt_eval_count=11, eval_count=3))
        message = asyncio.run(ns[_FUNCTION]("p", return_message=True))
        self.assertEqual(message["content"], "x")
        self.assertEqual(message["usage"], {"prompt_tokens": 11, "answer_tokens": 3})

    def test_a_payload_without_counts_still_reports_usage_keys(self):
        ns = _load(self.rec, _ok("x"))
        message = asyncio.run(ns[_FUNCTION]("p", return_message=True))
        self.assertEqual(message["usage"], {"prompt_tokens": None, "answer_tokens": None})


# ---------------------------------------------------------------------------
# The OpenAI-compatible branch: reasoning effort
# ---------------------------------------------------------------------------
def _openai_ok(content="ok"):
    return lambda url, body, n: FakeResponse(
        200, {"choices": [{"message": {"content": content}}]}
    )


class RecommendedSamplingTests(unittest.TestCase):
    """A model with author-recommended sampling gets those settings, not 0.0.

    Ollama reads GGUF `general.sampling.*` metadata when the request omits the
    fields, and /api/show returns the same metadata. Sending the recommended
    values keeps the app from silently overriding them with its greedy default.
    """

    def setUp(self):
        self.rec = Recorder()

    def test_the_model_recommended_sampling_replaces_the_greedy_default(self):
        self.rec.model_info = {
            "general.sampling.temp": 1,
            "general.sampling.top_p": 0.95,
            "general.sampling.top_k": 64,
        }
        ns = _load(self.rec, _ok("x"))
        asyncio.run(ns[_FUNCTION]("p"))
        _, body = self.rec.posts[0]
        self.assertEqual(body["options"],
                         {"temperature": 1.0, "top_p": 0.95, "top_k": 64})

    def test_a_caller_setting_still_wins_over_the_recommendation(self):
        self.rec.model_info = {
            "general.sampling.temp": 1,
            "general.sampling.top_p": 0.95,
            "general.sampling.top_k": 64,
        }
        ns = _load(self.rec, _ok("x"))
        asyncio.run(ns[_FUNCTION]("p", options={"temperature": 0.35}))
        _, body = self.rec.posts[0]
        self.assertEqual(body["options"],
                         {"temperature": 0.35, "top_p": 0.95, "top_k": 64})

    def test_a_model_without_a_recommendation_keeps_the_greedy_default(self):
        ns = _load(self.rec, _ok("x"))
        asyncio.run(ns[_FUNCTION]("p"))
        _, body = self.rec.posts[0]
        self.assertEqual(body["options"], {"temperature": 0.0})


class LocalLlmDirectiveTests(unittest.TestCase):
    """The server's model-routing directives, encoded in the wrapper.

    Tiny Granite is for short closed-label work (temp 0.2, schema, validate and
    escalate); small Gemma for fast short context; large Qwen4 (Strata, 128K) for
    long documents, exact names, restructuring, multi-turn or any tool use; and
    every validation failure escalates one tier up. Irreversible actions stay on
    Qwen4 and need human/tool verification.
    """

    def setUp(self):
        self.rec = Recorder()

    def _ns(self, responder, **overrides):
        return _load(self.rec, responder, **overrides)

    def test_directive_sampling_is_used_when_the_card_is_silent(self):
        cases = (
            ("granite3.3:2b", {"temperature": 0.2}),
            ("hf.co/google/gemma-4-E2B-it-qat-q4_0-gguf:latest",
             {"temperature": 1.0, "top_p": 0.95, "top_k": 64}),
            ("qwen4-35b-a3b-compact",
             {"temperature": 1.0, "top_p": 0.95, "top_k": 20}),
        )
        for model, expected in cases:
            with self.subTest(model=model):
                self.rec = Recorder()
                ns = self._ns(_ok("x"))
                asyncio.run(ns[_FUNCTION]("p", model=model,
                                         base_url="http://ollama:11434"))
                _, body = self.rec.posts[0]
                self.assertEqual(body["options"], expected)

    def test_server_recommendation_still_wins_over_the_directive(self):
        self.rec.model_info = {"general.sampling.temp": 0.7}
        ns = self._ns(_ok("x"))
        asyncio.run(ns[_FUNCTION]("p", model="granite3.3:2b"))
        _, body = self.rec.posts[0]
        self.assertEqual(body["options"]["temperature"], 0.7)

    def test_the_routing_plan_follows_the_directives(self):
        ns = self._ns(_ok("x"))
        short = "Client: Acme. Project: Apollo."
        long_text = "word " * 24000  # ~40K tokens > 8K
        history = [{"role": "user", "content": "hi"},
                   {"role": "assistant", "content": "hello"},
                   {"role": "user", "content": "again"}]
        cases = (
            ("short closed-label classification", dict(prompt=short, closed_label=True), "tiny"),
            ("short normalization task", dict(prompt=short, task="normalization"), "tiny"),
            ("short speed matters", dict(prompt=short, speed=True), "small"),
            ("short default", dict(prompt=short), "small"),
            ("long document", dict(prompt=long_text), "large"),
            ("exact numbers", dict(prompt=short, exact=True), "large"),
            ("any tool use", dict(prompt=short, tools=[{"type": "function"}]), "large"),
            ("multi-turn", dict(prompt=short, history=history), "large"),
            ("irreversible", dict(prompt=short, irreversible=True), "large"),
            ("long closed-label does not use tiny",
             dict(prompt="word " * 1500, closed_label=True), "small"),
        )
        for name, kwargs, expected in cases:
            with self.subTest(case=name):
                self.assertEqual(ns["plan_llm_tier"](**kwargs), expected)

    def test_escalation_is_one_tier_up(self):
        ns = self._ns(_ok("x"))
        self.assertEqual(ns["next_llm_tier"]("tiny"), "small")
        self.assertEqual(ns["next_llm_tier"]("small"), "large")
        self.assertEqual(ns["next_llm_tier"]("large"), "")

    def test_a_short_closed_label_call_auto_routes_to_granite(self):
        ns = self._ns(_ok("x"), SMALL_MODEL="gemma-4-e2b",
                      TINY_MODEL="granite3.3:2b",
                      LARGE_MODEL="qwen4-35b-a3b-compact",
                      LARGE_LLM_URL="http://ollama:11434",
                      LARGE_PROVIDER="ollama")
        asyncio.run(ns[_FUNCTION]("Client: Acme", closed_label=True))
        _, body = self.rec.posts[0]
        self.assertEqual(body["model"], "granite3.3:2b")

    def test_tool_use_forces_qwen4_even_from_a_small_explicit_tier(self):
        ns = self._ns(_ok("x"), SMALL_MODEL="gemma-4-e2b",
                      TINY_MODEL="granite3.3:2b",
                      LARGE_MODEL="qwen4-35b-a3b-compact",
                      LARGE_LLM_URL="http://ollama:11434",
                      LARGE_PROVIDER="ollama")
        asyncio.run(ns[_FUNCTION]("p", model="gemma-4-e2b",
                                 tools=[{"type": "function", "function": {"name": "x"}}]))
        _, body = self.rec.posts[0]
        self.assertEqual(body["model"], "qwen4-35b-a3b-compact")
        self.assertIn("tools", body)

    def test_multi_turn_and_long_prompts_force_qwen4(self):
        ns = self._ns(_ok("x"), SMALL_MODEL="gemma-4-e2b",
                      TINY_MODEL="granite3.3:2b",
                      LARGE_MODEL="qwen4-35b-a3b-compact",
                      LARGE_LLM_URL="http://ollama:11434",
                      LARGE_PROVIDER="ollama")
        history = [{"role": "user", "content": "a"},
                   {"role": "assistant", "content": "b"},
                   {"role": "user", "content": "c"}]
        asyncio.run(ns[_FUNCTION]("p", model="gemma-4-e2b", history=history))
        self.assertEqual(self.rec.posts[0][1]["model"], "qwen4-35b-a3b-compact")
        self.rec.posts.clear()
        asyncio.run(ns[_FUNCTION]("word " * 24000, model="gemma-4-e2b"))
        self.assertEqual(self.rec.posts[0][1]["model"], "qwen4-35b-a3b-compact")

    def test_irreversible_actions_force_qwen4(self):
        ns = self._ns(_ok("x"), SMALL_MODEL="gemma-4-e2b",
                      TINY_MODEL="granite3.3:2b",
                      LARGE_MODEL="qwen4-35b-a3b-compact",
                      LARGE_LLM_URL="http://ollama:11434",
                      LARGE_PROVIDER="ollama")
        asyncio.run(ns[_FUNCTION]("p", model="granite3.3:2b", irreversible=True))
        self.assertEqual(self.rec.posts[0][1]["model"], "qwen4-35b-a3b-compact")

    def test_validation_failure_escalates_extraction_one_tier(self):
        def responder(url, body, n):
            if n < 3:
                return FakeResponse(200, {"message": {"content": " A" * 40}})
            return FakeResponse(200, {"message": {"content": '["Anna Weber"]'}})

        ns = _guard_ns(self.rec, responder, TINY_MODEL="granite3.3:2b",
                       SMALL_MODEL="gemma-4-e2b",
                       LARGE_MODEL="qwen4-35b-a3b-compact",
                       SMALL_LLM_URL="http://ollama:11434",
                       LARGE_LLM_URL="http://ollama:11434",
                       LARGE_PROVIDER="ollama")
        answer = asyncio.run(ns["get_extraction_response"]("text", model="granite3.3:2b"))
        self.assertEqual(answer, '["Anna Weber"]')
        self.assertEqual(len(self.rec.posts), 3)
        self.assertEqual(self.rec.posts[0][1]["model"], "granite3.3:2b")
        self.assertEqual(self.rec.posts[-1][1]["model"], "gemma-4-e2b")
        self.assertIn("escalat", " ".join(self.rec.warnings).lower())

    def test_history_is_not_double_counted_in_the_token_estimate(self):
        """The harness passes both the prompt and a messages list that already
        contains it. Counting both made a 5K-token conversation look like 10K
        and force Qwen4 with no reason."""
        ns = self._ns(_ok("x"), SMALL_MODEL="gemma-4-e2b",
                      TINY_MODEL="granite3.3:2b",
                      LARGE_MODEL="qwen4-35b-a3b-compact",
                      LARGE_LLM_URL="http://ollama:11434",
                      LARGE_PROVIDER="ollama")
        text = "x" * 15000  # ~5K tokens once, ~10K if the prompt is added twice
        history = [{"role": "user", "content": text}]
        asyncio.run(ns[_FUNCTION](text, history=history))
        self.assertEqual(self.rec.posts[0][1]["model"], "gemma-4-e2b")

    def test_openai_top_k_is_passed_through_when_the_caller_sets_it(self):
        ns = self._ns(_openai_ok())
        asyncio.run(ns[_FUNCTION]("p", provider="openai",
                                 base_url="http://strata:8091/v1",
                                 model="qwen4-35b-a3b-compact",
                                 options={"top_k": 20}))
        _, body = self.rec.posts[0]
        self.assertEqual(body["top_k"], 20)


class OpenAIReasoningEffortTests(unittest.TestCase):
    """The large model is a reasoning model behind an OpenAI-compatible server.

    Its chat template accepts only xhigh, high, low and off and defaults to
    high when the field is absent. The app used to send no reasoning control on
    this path at all (`think: False` only exists on the Ollama body), so every
    large call thought at high effort and spent most of its answer budget
    before writing anything. The knob's legacy OpenAI-style aliases are
    normalised to the template's vocabulary before they reach the body.
    """

    def setUp(self):
        self.rec = Recorder()
        self._saved = {}
        for name in ("MEM_LARGE_REASONING_EFFORT", "MEM_LARGE_TEMPERATURE",
                     "MEM_LARGE_TOP_P"):
            self._saved[name] = os.environ.pop(name, None)

    def tearDown(self):
        for name, value in self._saved.items():
            if value is not None:
                os.environ[name] = value

    def _run(self, effort=None, **overrides):
        if effort is not None:
            overrides["LARGE_REASONING_EFFORT"] = effort
        ns = _load(self.rec, _openai_ok(), **overrides)
        asyncio.run(ns[_FUNCTION]("p", provider="openai",
                                 base_url="http://strata:8091/v1"))
        url, body = self.rec.posts[0]
        return url, body

    def test_reasoning_effort_is_sent_on_the_openai_body(self):
        url, body = self._run(effort="low")
        self.assertTrue(url.endswith("/chat/completions"), url)
        self.assertEqual(body["reasoning_effort"], "low")

    def test_the_shipping_default_is_low(self):
        """No env var, no override: the real default must reach the body."""
        _, body = self._run()
        self.assertEqual(body["reasoning_effort"], "low")

    def test_an_empty_knob_sends_no_reasoning_effort(self):
        """The off switch: an operator can omit the field entirely."""
        _, body = self._run(effort="")
        self.assertNotIn("reasoning_effort", body)

    def test_the_templates_vocabulary_is_enforced(self):
        ns = _load(self.rec, _openai_ok())
        normalize = ns["_normalize_reasoning_effort"]
        for raw, expected in (
            ("none", "off"), ("off", "off"), ("minimal", "low"),
            ("low", "low"), ("medium", "low"), ("high", "high"),
            ("xhigh", "xhigh"), ("max", "xhigh"), ("bogus", ""),
            ("", ""), (None, ""),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(normalize(raw), expected)

    def test_sampling_is_left_to_the_server_when_no_knob_is_set(self):
        """Strata applies the model's default_generation_settings (temperature
        1.0, top_p 0.95, top_k 20); sending a default 0.0 overrode them."""
        _, body = self._run()
        self.assertNotIn("temperature", body)
        self.assertNotIn("top_p", body)

    def test_explicit_sampling_knobs_are_sent(self):
        _, body = self._run(LARGE_TEMPERATURE=0.2, LARGE_TOP_P=0.9)
        self.assertEqual(body["temperature"], 0.2)
        self.assertEqual(body["top_p"], 0.9)

    def test_a_caller_sampling_option_wins_over_the_knob(self):
        ns = _load(self.rec, _openai_ok(), LARGE_TEMPERATURE=0.2)
        asyncio.run(ns[_FUNCTION]("p", provider="openai",
                                 base_url="http://strata:8091/v1",
                                 options={"temperature": 0.35}))
        _, body = self.rec.posts[0]
        self.assertEqual(body["temperature"], 0.35)


class KeepAliveTests(unittest.TestCase):
    """Ollama requests pin model residency so tiny/small stay warm."""

    def setUp(self):
        self.rec = Recorder()

    def test_default_requests_carry_a_thirty_minute_keep_alive(self):
        ns = _load(self.rec, _ok("x"))
        asyncio.run(ns[_FUNCTION]("p"))
        _, body = self.rec.posts[0]
        self.assertEqual(body["keep_alive"], "30m")

    def test_a_custom_keep_alive_is_sent(self):
        ns = _load(self.rec, _ok("x"), LLM_KEEP_ALIVE="1h")
        asyncio.run(ns[_FUNCTION]("p"))
        _, body = self.rec.posts[0]
        self.assertEqual(body["keep_alive"], "1h")

    def test_an_empty_keep_alive_omits_the_field(self):
        ns = _load(self.rec, _ok("x"), LLM_KEEP_ALIVE="")
        asyncio.run(ns[_FUNCTION]("p"))
        _, body = self.rec.posts[0]
        self.assertNotIn("keep_alive", body)


class LlmStatsLogTests(unittest.TestCase):
    """One machine-readable line per chat call, independent of LOG_LEVEL.

    Production runs at WARNING and commit 81895e9 demoted the request/response
    lines to INFO, so request volume by model and outcome no longer survives in
    memory-vault.log. llm_stats.log is written through its own logger for the
    same reason search_stats.log is: a WARNING-level deployment must not be able
    to silence the only record of how much model traffic there was.
    """

    def setUp(self):
        self.rec = Recorder()

    def _stats_line(self):
        self.assertEqual(len(self.rec.stats), 1, msg=self.rec.stats)
        return self.rec.stats[0]

    def _stats_fields(self):
        line = self._stats_line()
        self.assertTrue(line.startswith("llm_stats "), msg=line)
        return json.loads(line[len("llm_stats "):])

    def test_a_successful_chat_writes_one_stats_line_with_the_fields(self):
        ns = _load(self.rec, _ok("hello"), SMALL_MODEL="qwen3.5:2b")
        asyncio.run(ns[_FUNCTION]("prompt", system="sys", label="unit"))
        line = self._stats_line()
        for needle in ('"kind": "chat"', '"model": "qwen3.5:2b"',
                       '"label": "unit"', '"outcome": "success"',
                       '"prompt_chars": 6', '"system_chars": 3',
                       '"content_chars": 5', '"elapsed_s":'):
            self.assertIn(needle, line)

    def test_a_timeout_writes_one_stats_line_with_its_outcome(self):
        ns = _load(self.rec, lambda u, b, n: FakeTimeoutException("read timeout"))
        with self.assertRaises(RuntimeError):
            asyncio.run(ns[_FUNCTION]("p"))
        self.assertIn('"outcome": "timeout"', self._stats_line())

    def test_an_http_error_writes_one_stats_line_with_its_outcome(self):
        ns = _load(self.rec,
                   lambda u, b, n: FakeResponse(500, text="boom", is_error=True))
        with self.assertRaises(RuntimeError):
            asyncio.run(ns[_FUNCTION]("p"))
        line = self._stats_line()
        self.assertIn('"outcome": "http_error"', line)
        self.assertIn('"status": 500', line)

    def test_conversation_id_lands_in_the_stats_line(self):
        """The harness stamps one id per conversation, and the stats line is
        where an LLM call records it -- one line per call, never a second one.
        """
        ns = _load(self.rec, _ok("hello"))
        asyncio.run(ns[_FUNCTION]("hi", conversation_id="conv-123"))
        self.assertEqual(self._stats_fields().get("conversation_id"), "conv-123")

    def test_an_empty_conversation_id_adds_no_key(self):
        """The parameter is additive and optional: a caller that passes nothing
        (every existing call site) must get the stats line it always got.
        """
        ns = _load(self.rec, _ok("hello"))
        asyncio.run(ns[_FUNCTION]("hi"))
        self.assertNotIn("conversation_id", self._stats_fields())


class ContentLoggingTests(unittest.TestCase):
    """The request and the answer must be recoverable from the log alone.

    Only the character counts were logged, so a mis-scoped or hallucinating
    answer could not be inspected after the fact — you had to reproduce the call
    to see what the model had actually been shown and said. That is exactly the
    question you want answered when a reclassify produces a wrong link.

    Note this writes entry and meeting text to the log file, which is why
    MEM_LLM_LOG_CHARS=0 turns it off and why the truncation is capped.
    """

    def setUp(self):
        self.rec = Recorder()

    def _excerpt(self, **overrides):
        ns = _load(self.rec, _ok(), **overrides)
        return ns["_llm_excerpt"]

    # --- the excerpt helper -------------------------------------------------
    def test_text_within_the_budget_is_returned_untouched(self):
        """One test covers the group because both cases are the single property
        "text that fits is passed through byte for byte", and each case asserts
        its own exact output — so "no truncation marker" is a consequence of the
        equality rather than a weaker separate check.
        """
        ex = self._excerpt()
        for label, text in (("short", "hello"), ("at the default budget", "a" * 1000)):
            with self.subTest(case=label):
                self.assertEqual(ex(text), text)

    def test_text_over_the_budget_keeps_the_head_and_reports_the_remainder(self):
        """The first question is always 'how much is there that I can't see'.

        One test covers the group because both cases are the single property
        "over the limit, keep the head and say what was dropped", and each case
        carries its own expected head length and marker.
        """
        ex = self._excerpt()
        cases = (
            ("default budget", "a" * 5000, None, "a" * 1000, "+4000 more chars"),
            ("explicit limit", "a" * 100, 10, "a" * 10, "+90 more chars"),
        )
        for label, text, limit, head, marker in cases:
            with self.subTest(case=label):
                out = ex(text) if limit is None else ex(text, limit)
                self.assertTrue(out.startswith(head), msg=repr(out[:40]))
                self.assertIn(marker, out)

    def test_newlines_are_escaped_so_one_event_stays_one_line(self):
        ex = self._excerpt()
        out = ex("line one\nline two\r\nline three\ttabbed")
        self.assertNotIn("\n", out)
        self.assertNotIn("\r", out)
        self.assertIn("\\n", out)
        self.assertIn("\\t", out)

    def test_backslashes_are_escaped_before_the_whitespace_rules(self):
        ex = self._excerpt()
        self.assertEqual(ex("a\\b"), "a\\\\b")

    def test_a_limit_of_zero_logs_sizes_only(self):
        ex = self._excerpt(LLM_LOG_CHARS=0)
        self.assertEqual(ex("secret content"), "")


    # --- the content actually reaches the log line -------------------------
    def test_every_content_field_reaches_the_log(self):
        """One test covers the group because all three are the single property
        "each field the caller passed is recoverable from a log line", and each
        case asserts its own exact substring *within one record* — so a dropped
        field cannot hide behind another field being logged. The record is
        pinned by its own prefix too: the answer is required in the *result*
        line specifically, because the raw response body is echoed on the
        request/response pair and would otherwise satisfy the check on its own.
        """
        cases = (
            ("prompt",
             {"prompt": "Find the client named Deutsche Bank."}, "x",
             "Find the client named Deutsche Bank.", "Ollama request"),
            ("system prompt",
             {"prompt": "q", "system": "You are a scope classifier."}, "x",
             "You are a scope classifier.", "Ollama request"),
            ("the model's answer",
             {"prompt": "q"}, '{"client": "Deutsche Bank (DB)"}',
             'Deutsche Bank (DB)', "Ollama result: chat"),
        )
        for label, kwargs, content, expected, record in cases:
            with self.subTest(case=label):
                rec = Recorder()
                ns = _load(rec, _ok(content))
                asyncio.run(ns[_FUNCTION](**kwargs))
                self.assertTrue(
                    any(record in w and expected in w
                        for w in rec.warnings + rec.infos),
                    msg=f"{expected!r} is not in the {record!r} line: "
                        f"{rec.warnings + rec.infos}",
                )

    def test_a_huge_prompt_does_not_land_in_the_log_unbounded(self):
        """A 40k-char entry must not put 40k chars on every reclassify line."""
        ns = _load(self.rec, _ok("x"))
        asyncio.run(ns[_FUNCTION]("q" * 40000))
        request_line = next(
            w for w in self.rec.infos if "Ollama request" in w
        )
        self.assertIn("+39000 more chars", request_line)
        self.assertLess(len(request_line), 1400)

    def test_every_logged_line_stays_single_line(self):
        """One logical event, one line — otherwise grep reads fragments."""
        ns = _load(self.rec, _ok("line one\nline two"))
        asyncio.run(ns[_FUNCTION]("first\nsecond\nthird", system="sys\nprompt"))
        for line in self.rec.warnings + self.rec.infos + self.rec.errors:
            self.assertNotIn("\n", line, msg=f"embedded newline in: {line!r}")

    def test_content_logging_can_be_switched_off_end_to_end(self):
        ns = _load(self.rec, _ok("SENSITIVE ANSWER"), LLM_LOG_CHARS=0)
        asyncio.run(ns[_FUNCTION]("SENSITIVE PROMPT"))
        joined = " ".join(self.rec.warnings + self.rec.infos)
        self.assertNotIn("SENSITIVE PROMPT", joined)
        self.assertNotIn("SENSITIVE ANSWER", joined)
        # the sizes are still there, which is the point of the knob
        self.assertIn("prompt_chars=", joined)
        self.assertIn("content_chars=", joined)


# ---------------------------------------------------------------------------
# The prompt-cache receipt
# ---------------------------------------------------------------------------
class ExtractionTimingLogTests(unittest.TestCase):
    """A labelled call logs Ollama's own timings at INFO; an unlabelled one does not.

    Ollama reuses the KV cache for the longest common token prefix of
    consecutive requests to a loaded model, and `prompt_eval_count` is what it
    actually evaluated — so this receipt is how the interleaved diary
    extraction (extract_diary_signals) is verified in production: a count well
    below the prompt's ~len/3 tokens says the prefix was served from the cache,
    and a full count says the prefix diverged. The line is gated on `label`
    because it is a measurement for the extraction path, not chat traffic.
    """

    def setUp(self):
        self.rec = Recorder()

    def test_a_labelled_call_logs_one_timing_line(self):
        # prompt_eval_count and prompt_eval_duration both > 0 so the summary
        # carries the prompt half, not only `answer=N tok`.
        payload = {"message": {"content": "ok"}, "prompt_eval_count": 120,
                   "prompt_eval_duration": 400_000_000, "eval_count": 40,
                   "eval_duration": 300_000_000}
        ns = _load(self.rec, lambda url, body, n: FakeResponse(200, payload))
        asyncio.run(ns[_FUNCTION]("p", label="extract_diary_keywords window 1/1"))
        # Filter for the receipt itself: the routine request/response/result
        # lines are INFO now too, so counting infos no longer isolates it.
        timing_lines = [l for l in self.rec.infos
                        if l.startswith("[extract_diary_keywords window 1/1]")]
        self.assertEqual(len(timing_lines), 1)
        line = timing_lines[0]
        for needle in ("[extract_diary_keywords window 1/1]", "prompt=120 tok",
                       "prompt_chars=1", "answer=40 tok"):
            self.assertTrue(needle in line, msg=f"{needle!r} missing from: {line}")

    def test_an_unlabelled_call_writes_no_timing_line(self):
        ns = _load(self.rec, _ok("ok"))
        asyncio.run(ns[_FUNCTION]("p"))
        # Timing lines are the ones opening with "[label]"; the routine
        # request/result INFO lines are expected and are not the receipt.
        self.assertEqual([l for l in self.rec.infos if l.startswith("[")], [])

    def test_a_failed_call_writes_no_timing_line(self):
        """The receipt is for an answer; the failure paths have their own lines."""
        ns = _load(self.rec,
                   lambda url, body, n: FakeTimeoutException("read timed out"))
        with self.assertRaises(RuntimeError):
            asyncio.run(ns[_FUNCTION]("p", label="extraction"))
        self.assertEqual([l for l in self.rec.infos if l.startswith("[")], [])


# ---------------------------------------------------------------------------
# gui.py: a 503 must say why
# ---------------------------------------------------------------------------
class EmptyAnswerTimingTests(unittest.TestCase):
    """An empty answer must say *why*, and the cause is in Ollama's own body.

    Production: `content:""`, `done_reason:"stop"`, `eval_count:1`, and
    `prompt_eval_duration` 85 s over 2449 tokens — with every other model
    unloaded. ~29 tok/s is CPU inference, so the old wording ("check docker logs
    ollama for memory pressure") sent the reader to the wrong fault entirely.
    """

    # The numbers from the report, in Ollama's nanosecond fields.
    SLOW = {"prompt_eval_count": 2449, "prompt_eval_duration": 85_123_989_000,
            "eval_count": 1, "eval_duration": 1_000,
            "load_duration": 2_738_199_161, "done_reason": "stop"}

    def test_the_helper_summarises_the_numbers_and_flags_cpu_speed(self):
        ns = _load(Recorder(), _ok("x"))
        summary = ns["_ollama_timing"](json.dumps(self.SLOW))
        self.assertIn("prompt=2449 tok in 85.1s", summary)
        self.assertIn("29 tok/s", summary,
                      msg="a rate in the tens of tok/s is the diagnosis")
        self.assertIn("100% GPU", summary,
                      msg="the check is `ollama ps`, not the model's memory")
        self.assertIn("answer=1 tok", summary)
        self.assertIn("done_reason=stop", summary)
        self.assertIn("load=2.7s", summary)

    def test_a_gpu_speed_prompt_evaluation_is_not_blamed_on_the_cpu(self):
        fast = dict(self.SLOW, prompt_eval_duration=500_000_000)  # 2449 tok in 0.5s
        summary = _load(Recorder(), _ok("x"))["_ollama_timing"](json.dumps(fast))
        self.assertIn("4898 tok/s", summary)
        self.assertNotIn("100% GPU", summary,
                         msg="a fast empty answer is a different fault; do not "
                             "send every operator to the GPU overlay")

    def test_an_unreadable_body_says_nothing_rather_than_raising(self):
        timing = _load(Recorder(), _ok("x"))["_ollama_timing"]
        for body in ("not json", "", "[]", "null"):
            with self.subTest(body=body):
                self.assertEqual(timing(body), "")

    def test_the_logged_error_carries_the_timing(self):
        rec = Recorder()
        ns = _load(rec, lambda url, body, n: FakeResponse(200, {
            "message": {"content": ""}, **self.SLOW,
        }))
        self.assertEqual(asyncio.run(ns[_FUNCTION]("a prompt")), "")
        logged = "\n".join(rec.errors)
        self.assertIn("LLM returned no content", logged)
        self.assertIn("85.1s", logged,
                      msg="the elapsed prompt evaluation is the whole diagnosis")
        self.assertIn("100% GPU", logged)


class ServiceUnavailableLoggingTests(unittest.TestCase):
    """Every 503 in gui.py is produced by this helper.

    The reason used to be formatted into an HTTPException and thrown away. The
    access log recorded the status; nothing recorded the cause. The most
    informative message in the codebase — "Another maintenance operation is
    running" — was the one that never got logged.
    """

    def _api_source(self):
        # The 503 helper moved to auth.py with the auth routes. api_source()
        # concatenates every api module, so these assertions still scan the
        # source that ships rather than a copy of it.
        return source_lookup.api_source()

    def test_every_503_goes_through_the_helper_and_no_bare_one_survives(self):
        """One test covers the group because the two halves are one rule: every
        503 routes through the logging helper, and no unlogged bare form is
        left behind. Presence is asserted first, so the absence cannot be
        satisfied by deleting the routes.
        """
        source = self._api_source()
        self.assertGreater(
            source.count("raise _service_unavailable(e)"), 0,
            msg="no 503 routes through the logging helper at all")
        self.assertNotIn(
            "raise HTTPException(status_code=503, detail=str(e))", source
        )

    def test_the_helper_logs_before_it_builds_the_response(self):
        source = self._api_source()
        self.assertIn("def _service_unavailable(",
                      source, msg="the 503 logging helper is missing")
        segment = _def_segment(source, "_service_unavailable")
        self.assertIn("error", segment, msg=(
            "the helper must log the reason; a 503 with no logged cause is what "
            "made this failure take a log dive to explain"
        ))
        self.assertIn("HTTPException(status_code=503", segment)

    def test_the_helper_returns_an_exception_rather_than_raising(self):
        """`raise _service_unavailable(e)` needs a return, not a bare raise."""
        source = self._api_source()
        segment = _def_segment(source, "_service_unavailable")
        self.assertIn("return HTTPException(", segment)


# ---------------------------------------------------------------------------
# gui.py + dashboard.html: a 409 must say why, on both ends
# ---------------------------------------------------------------------------
class ConflictLoggingTests(unittest.TestCase):
    """The 409 sibling of the 503 rule above, plus the half that makes it reach
    the user at all.

    A 409 on a single-item reclassify is what prompted this: the access log said
    `409 Conflict` and nothing else, and the browser said "Reclassify failed".
    The server had built an actionable message the whole time --
    "Fact ... has a client/project set manually. Clear the client/project first"
    -- and it was discarded at *both* ends independently, so neither the log nor
    the screen could show it.

    Both halves are asserted, because fixing one alone leaves the user exactly
    as informed as before: logging the reason nobody can read, or showing a
    reason the server never emitted.
    """

    TEMPLATE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "templates", "dashboard.html")

    def _gui_source(self):
        # The 409 helper moved to routes_clients.py with its routes.
        # api_source() concatenates every api module, so these assertions
        # still scan the source that ships rather than a copy of it.
        return source_lookup.api_source()

    def _html(self):
        # The dashboard JS is split across js/*.js and the entry template's
        # inline remainder; dashboard_source() is the whole front end.
        return source_lookup.dashboard_source()

    def test_every_409_goes_through_the_helper_and_no_bare_one_survives(self):
        """One test covers the group because the two halves are one rule: every
        409 routes through the logging helper and no unlogged bare form is left.
        Presence first, so the absence cannot be satisfied by deleting the
        routes.
        """
        source = self._gui_source()
        self.assertGreater(source.count("raise _conflict(e)"), 0,
                           msg="no 409 routes through the logging helper at all")
        self.assertNotIn("raise HTTPException(status_code=409, detail=str(e))", source)

    def test_the_helper_logs_and_returns_rather_than_raising(self):
        source = self._gui_source()
        self.assertIn("def _conflict(", source,
                      msg="the 409 logging helper is missing")
        segment = _def_segment(source, "_conflict")
        self.assertIn("info(", segment,
                      msg="a 409 with no logged cause is a bare status in the access log")
        self.assertIn("HTTPException(status_code=409", segment)
        self.assertIn("return HTTPException(", segment)

    def test_the_helper_logs_at_info_not_error(self):
        """A refusal is the guard working. ERROR would bury it in real failures."""
        source = self._gui_source()
        segment = _def_segment(source, "_conflict")
        # Presence first: an absent info( line must not make the .error( check
        # pass.
        self.assertIn("info(", segment)
        self.assertNotIn(".error(",
                         segment,
                         "a 409 is an expected refusal, not a failure")

    def test_a_rejected_call_carries_the_servers_detail(self):
        """`Promise.reject(r)` handed back a bare Response.

        The reason lives in the JSON body, so `.status` worked and nothing else
        did. The body is consumed lazily, so it cannot be recovered later by a
        caller that did not know to ask for it.
        """
        html = self._html()
        self.assertFalse(
            "Promise.reject(r)" in html,
            "a failed api call is rejecting with the bare Response again, so the "
            "detail in the body is unreachable")
        self.assertIn("async function apiFail(", html)
        self.assertIn("err.detail = detail;", html,
                      "apiFail must attach the parsed detail for callers to read")
        self.assertIn("err.status = r.status;", html,
                      "nine call sites branch on e.status, so it must survive")

    def test_every_api_verb_goes_through_the_shared_failure_path(self):
        """A new verb added with the old idiom silently drops its reason again."""
        html = self._html()
        for verb in ("get", "post", "put", "delete"):
            line = re.search(rf"^\s*{verb}:\s*(.+)$", html, re.M)
            self.assertIsNotNone(line, f"the api object no longer defines {verb}")
            self.assertIn("apiFail(r)", line.group(1),
                          f"api.{verb} does not route its failure through apiFail")

    def test_the_reclassify_toasts_show_the_reason(self):
        html = self._html()
        self.assertNotIn("toast('⚠️ Reclassify failed')", html,
                         "the reclassify handlers still throw the reason away")
        self.assertEqual(html.count("toastApiError(e, 'Reclassify failed')"), 2,
                         "both the fact and the diary reclassify handler must surface it")

    def test_toast_api_error_falls_back_when_there_is_no_detail(self):
        """Preferring the server's text must not make the common case silent."""
        html = self._html()
        start = html.find("function toastApiError(")
        self.assertNotEqual(start, -1, msg="toastApiError is missing")
        end = html.find("\n  }", start)
        segment = html[start:end]
        self.assertIn("e.detail", segment, "the server's detail is never read")
        self.assertIn("fallback", segment, "there is no message for a detail-less failure")


class OllamaFailureHintTests(unittest.TestCase):
    """A dead GPU must be named as one, not reported as "HTTP 500".

    Production: `ggml_vulkan: device lost on Vulkan0`, then Ollama's CPU fallback
    aborted on a llama.cpp assertion and dumped core. The 500 that reached the app
    was really "the card ran out of room", and the runner is gone, so the next
    call fails too — no retry helps and only a restart does.
    """

    DEVICE_LOST = ('{"error":"llama-server terminated: signal: aborted (core '
                   'dumped); ggml_vulkan: device lost on Vulkan0"}')

    def _hint(self, body):
        ns = _load(Recorder(), _ok("x"))
        return ns["_ollama_failure_hint"](body)

    def test_a_lost_device_names_the_restart_and_the_knobs(self):
        hint = self._hint(self.DEVICE_LOST)
        self.assertIn("restart ollama", hint)
        self.assertIn("OLLAMA_MAX_LOADED_MODELS", hint,
                      msg="the knob that keeps the card from over-committing is "
                          "the only durable fix")
        self.assertIn("4 GB", hint,
                      msg="the card size is the reason the knobs exist")

    def test_a_terminated_runner_alone_is_enough(self):
        # The abort line arrives without the Vulkan line when the CPU runner is
        # the one that died.
        self.assertTrue(self._hint("llama-server terminated: signal: aborted"))

    def test_an_ordinary_error_gets_no_hint(self):
        # A 404 for a missing model has its own remedy and must not be sent to
        # the GPU section.
        for body in ('{"error":"model \\"nope\\" not found"}', "", "read timeout"):
            with self.subTest(body=body):
                self.assertEqual(self._hint(body), "")


# ---------------------------------------------------------------------------
# The defect: extraction degenerates at temperature 0 and said nothing
# ---------------------------------------------------------------------------
_GUARD = (
    "get_extraction_response",
    "is_degenerate_answer",
    "is_repeat_abort",
    "EXTRACT_SAMPLING",
    "EXTRACT_SAMPLING_RETRY",
    "DEGENERATE_RUN_TOKENS",
    "DEGENERATE_REPEAT_SHARE",
)

_REPEAT_BODY = '{"error":"prediction aborted, token repeat limit reached"}'


def _guard_ns(recorder, responder, **overrides):
    return _load(recorder, responder, extra=_GUARD, **overrides)


class ExtractionDecodeGuardTests(unittest.TestCase):
    """The people extractor's decode guard, driven against a scripted model.

    Behavioural on purpose, for the reason this whole file exists: every defect
    here is "the answer came back and nothing happened", which no source
    assertion can see. The production record is one window that answered
    `" A A A A A A ..."` to `done_reason: length`, one that answered `""` to
    `done_reason: stop`, and two that aborted with `token repeat limit
    reached` — and the extractor turned all four into "no people here".
    """

    def setUp(self):
        self.rec = Recorder()

    # -- the good path ----------------------------------------------------
    def test_a_usable_answer_costs_one_call(self):
        ns = _guard_ns(self.rec, _ok('["Anna Weber"]'))
        answer = asyncio.run(ns["get_extraction_response"]("text", model="m"))
        self.assertEqual(answer, '["Anna Weber"]')
        self.assertEqual(len(self.rec.posts), 1,
                         msg="a good answer must not be asked for twice")
        self.assertEqual([w for w in self.rec.warnings if "degenerate" in w], [],
                         msg="a good answer must not be reported as a loop")

    def test_the_first_attempt_carries_a_repeat_penalty(self):
        """The penalty is the fix for the looping decode, so it has to be on
        the first attempt rather than only on the retry; no temperature is
        pinned, so the model's recommended baseline (or the greedy fallback
        when it has none) stays in force."""
        ns = _guard_ns(self.rec, _ok('["Anna Weber"]'))
        asyncio.run(ns["get_extraction_response"]("text", model="m"))
        options = self.rec.posts[0][1]["options"]
        self.assertEqual(options["temperature"], 0.0,
                         msg="no recommendation here, so the greedy fallback")
        self.assertGreater(options["repeat_penalty"], 1.0)
        self.assertGreater(options["repeat_last_n"], 0)
        self.assertNotIn("temperature", ns["EXTRACT_SAMPLING"],
                         msg="the guard must not pin a temperature")

    # -- the three degenerate shapes production produced ------------------
    def test_an_empty_answer_is_retried(self):
        def responder(url, body, n):
            return FakeResponse(200, {"message": {"content": "" if n == 1 else '["Anna Weber"]'}})

        ns = _guard_ns(self.rec, responder)
        answer = asyncio.run(ns["get_extraction_response"]("text", model="granite3.3:2b"))
        self.assertEqual(answer, '["Anna Weber"]')
        self.assertEqual(len(self.rec.posts), 2)

    def test_a_sentence_of_one_token_is_degenerate(self):
        """`" A A A A ..."` is what the model actually sent: 80 tokens, not
        empty, and unparseable — so it has to be classified here or the window
        silently yields nothing."""
        ns = _guard_ns(self.rec, _ok("ok"))
        self.assertTrue(ns["is_degenerate_answer"](" A" * 40))

    def test_a_real_answer_is_not_degenerate(self):
        ns = _guard_ns(self.rec, _ok("ok"))
        self.assertFalse(ns["is_degenerate_answer"]('["Anna Weber", "Tom Berg"]'))
        self.assertFalse(ns["is_degenerate_answer"]("[]"),
                         msg="a genuine empty array is an answer, not a loop")
        self.assertFalse(ns["is_degenerate_answer"]("A"))
        self.assertTrue(ns["is_degenerate_answer"]("   "))
        self.assertTrue(ns["is_degenerate_answer"](None))

    def test_the_degenerate_answer_is_retried_with_different_sampling(self):
        def responder(url, body, n):
            if n == 1:
                return FakeResponse(200, {"message": {"content": " A" * 40}})
            return FakeResponse(200, {"message": {"content": '["Anna Weber"]'}})

        ns = _guard_ns(self.rec, responder)
        answer = asyncio.run(ns["get_extraction_response"]("text", model="granite3.3:2b"))
        self.assertEqual(answer, '["Anna Weber"]')
        first = self.rec.posts[0][1]["options"]
        second = self.rec.posts[1][1]["options"]
        self.assertNotEqual(first, second,
                            msg="a retry at the same sampling is the same decode again")
        self.assertGreater(second["temperature"], 0.0)
        self.assertGreater(second["repeat_penalty"], first["repeat_penalty"])

    def test_a_repeat_abort_is_retried(self):
        def responder(url, body, n):
            if n == 1:
                return FakeResponse(500, {"error": "prediction aborted, token repeat limit reached"},
                                    text=_REPEAT_BODY, is_error=True)
            return FakeResponse(200, {"message": {"content": '["Anna Weber"]'}})

        ns = _guard_ns(self.rec, responder)
        answer = asyncio.run(ns["get_extraction_response"]("text", model="granite3.3:2b"))
        self.assertEqual(answer, '["Anna Weber"]')
        self.assertEqual(len(self.rec.posts), 2)

    def test_a_second_repeat_abort_is_not_a_third_attempt(self):
        ns = _guard_ns(
            self.rec,
            lambda u, b, n: FakeResponse(500, {"error": "token repeat limit"},
                                         text=_REPEAT_BODY, is_error=True),
        )
        with self.assertRaises(RuntimeError):
            asyncio.run(ns["get_extraction_response"]("text", model="m"))
        self.assertEqual(len(self.rec.posts), 2,
                         msg="exactly one retry — a loop does not get a third try")

    def test_a_timeout_is_not_retried(self):
        """Being asked twice does not fix a budget, and the second call would
        spend it again. Only the degenerate shapes get a second attempt."""
        ns = _guard_ns(self.rec, lambda u, b, n: FakeTimeoutException("read timeout"))
        with self.assertRaises(RuntimeError):
            asyncio.run(ns["get_extraction_response"]("text", model="m"))
        self.assertEqual(len(self.rec.posts), 1)

    # -- what the caller and the log see ----------------------------------
    def test_two_unusable_answers_return_the_last_one_rather_than_raising(self):
        """Every caller has a deliberate "no names here" path. Raising would
        turn a degraded window into a failed diary save, trading a recall loss
        for an outage."""
        ns = _guard_ns(self.rec, _ok(" A" * 40))
        answer = asyncio.run(ns["get_extraction_response"]("text", model="granite3.3:2b"))
        self.assertEqual(answer.strip(), (" A" * 40).strip(),
                         msg="the last answer is returned as-is, not repaired")
        blob = " ".join(self.rec.warnings)
        self.assertIn("granite3.3:2b", blob)
        self.assertIn("ollama ps", blob)

    def test_the_caller_predicate_decides_whether_an_answer_is_usable(self):
        """A genuine `[]` must pass: "no people in this window" is a real
        answer, and retrying it doubles the cost of every quiet window."""
        calls = []

        def is_good(text):
            calls.append(text)
            return text.strip().startswith("[")

        ns = _guard_ns(self.rec, _ok("[]"))
        asyncio.run(ns["get_extraction_response"]("text", model="m", is_good=is_good))
        self.assertEqual(len(self.rec.posts), 1)
        self.assertEqual(calls, ["[]"])

    def test_a_failing_predicate_retries_instead_of_crashing(self):
        ns = _guard_ns(self.rec, _ok("nonsense"))
        answer = asyncio.run(
            ns["get_extraction_response"]("t", model="m", is_good=lambda t: 1 / 0)
        )
        self.assertEqual(answer, "nonsense")
        self.assertEqual(len(self.rec.posts), 2)

    def test_the_label_names_the_window_in_every_line(self):
        """`extract_people_names window 3/7` is the difference between a log
        that says "something failed" and one that says which part of a 40k
        entry produced no names."""
        ns = _guard_ns(self.rec, _ok(" A" * 40))
        asyncio.run(ns["get_extraction_response"]("t", model="m", label="w 3/7"))
        blob = " ".join(self.rec.warnings)
        self.assertIn("w 3/7", blob)

    def test_the_repeat_abort_predicate_ignores_case_and_empty_messages(self):
        ns = _guard_ns(self.rec, _ok("ok"))
        self.assertTrue(ns["is_repeat_abort"](_REPEAT_BODY))
        self.assertTrue(ns["is_repeat_abort"](RuntimeError("TOKEN REPEAT LIMIT reached")))
        self.assertFalse(ns["is_repeat_abort"](None))
        self.assertFalse(ns["is_repeat_abort"]("read timeout"))


# ---------------------------------------------------------------------------
# mcp_logging: routine tool stats are INFO, failures WARNING, args bounded
# ---------------------------------------------------------------------------
class McpToolLogLevelTests(unittest.TestCase):
    """`log_mcp_interaction` lifted from mcp_logging.py (unimportable here:
    it imports `common`, which needs the DB drivers).

    The defect: every successful tool call logged at WARNING with its full
    argument dict, so at production LOG_LEVEL=WARNING the per-call stats
    were the majority of memory-vault.log and a diary save logged its whole
    body. Success must be INFO, failure WARNING, and a long argument value
    must be cut with the remainder counted.
    """

    def _ns(self):
        import logging as _logging
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "src/mem_mcp/core/mcp_logging.py")
        with open(path, encoding="utf-8") as fh:
            source = fh.read()
        tree = ast.parse(source)
        chunks = []
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name in (
                    "_truncate_for_log", "log_mcp_interaction"):
                chunks.append(ast.get_source_segment(source, node))
            elif isinstance(node, ast.Assign) and any(
                    isinstance(t, ast.Name) and t.id == "_MCP_LOG_LEVEL"
                    for t in node.targets):
                chunks.append(ast.get_source_segment(source, node))

        class _FakeStructLogger:
            def __init__(self):
                self.records = []

            def info(self, msg, **kw):
                self.records.append(("info", msg, kw))

            def warning(self, msg, **kw):
                self.records.append(("warning", msg, kw))

        fake = _FakeStructLogger()
        ns = {"logger": fake, "logging": _logging, "LOG_LEVEL": _logging.WARNING}
        exec("\n\n".join(chunks), ns)
        return ns, fake

    def test_a_successful_call_logs_at_info_not_warning(self):
        ns, fake = self._ns()
        ns["log_mcp_interaction"]("search_facts", {"q": "x"}, result="ok",
                                  duration_ms=1.0)
        self.assertEqual([r[0] for r in fake.records], ["info"])

    def test_a_failed_call_logs_at_warning(self):
        ns, fake = self._ns()
        ns["log_mcp_interaction"]("search_facts", {"q": "x"}, error="boom")
        self.assertEqual([r[0] for r in fake.records], ["warning"])

    def test_a_soft_error_result_logs_at_warning(self):
        ns, fake = self._ns()
        ns["log_mcp_interaction"]("search_facts", {"q": "x"}, result="Error: nope")
        self.assertEqual([r[0] for r in fake.records], ["warning"])

    def test_a_long_argument_is_truncated_with_the_remainder_counted(self):
        ns, fake = self._ns()
        ns["log_mcp_interaction"]("diary_save_entry",
                                  {"content": "x" * 5000}, result="ok")
        logged = fake.records[0][2]["arguments"]["content"]
        self.assertLessEqual(len(logged), 520)
        self.assertIn("+4500 chars", logged)

    def test_the_file_level_sits_below_warning_but_above_error(self):
        import logging as _logging
        ns, _fake = self._ns()
        self.assertEqual(ns["_MCP_LOG_LEVEL"], _logging.INFO,
                         msg="WARNING deployments keep mcp_tools.log at INFO")
        ns2 = dict(ns)
        ns2["LOG_LEVEL"] = _logging.ERROR
        exec("_MCP_LOG_LEVEL = min(LOG_LEVEL, logging.INFO) "
             "if LOG_LEVEL <= logging.WARNING else LOG_LEVEL", ns2)
        self.assertEqual(ns2["_MCP_LOG_LEVEL"], _logging.ERROR,
                         msg="an operator-set ERROR must still silence the file")


# ---------------------------------------------------------------------------
# Structured output: the `format` schema and its no-format fallback
# ---------------------------------------------------------------------------
_FORMAT_SCHEMA = {
    "type": "object",
    "properties": {"keywords": {"type": "array", "items": {"type": "string"}}},
    "required": ["keywords"],
    "additionalProperties": False,
}


class FormatSchemaTests(unittest.TestCase):
    """A schema that the model's sampler cannot initialise must not turn a
    working call into a failed one. Measured live on Ollama 0.40.22: the
    one tested GGUF answers a schema-constrained request with HTTP 400
    'Failed to initialize samplers' while the identical request without
    `format` works. The fallback retry is what makes adopting schemas in
    production safe against that class of model."""

    def setUp(self):
        self.rec = Recorder()

    def test_format_reaches_the_request_body(self):
        ns = _load(self.rec, _ok('{"keywords": []}'))
        asyncio.run(ns["get_llm_response"]("t", model="m", format=_FORMAT_SCHEMA))
        self.assertEqual(self.rec.posts[0][1].get("format"), _FORMAT_SCHEMA)

    def test_no_format_key_by_default(self):
        ns = _load(self.rec, _ok("ok"))
        asyncio.run(ns["get_llm_response"]("t", model="m"))
        self.assertNotIn("format", self.rec.posts[0][1],
                         msg="callers that did not ask for a schema must send the old body")

    def test_an_http_error_with_format_retries_once_without_it(self):
        def responder(url, body, n):
            if n == 1:
                return FakeResponse(400, {"error": "Failed to initialize samplers"},
                                    text='{"error":"Failed to initialize samplers"}',
                                    is_error=True)
            return FakeResponse(200, {"message": {"content": '{"keywords": []}'}})

        ns = _load(self.rec, responder)
        answer = asyncio.run(ns["get_llm_response"]("t", model="m", format=_FORMAT_SCHEMA))
        self.assertEqual(answer, '{"keywords": []}')
        self.assertEqual(len(self.rec.posts), 2)
        self.assertIn("format", self.rec.posts[0][1])
        self.assertNotIn("format", self.rec.posts[1][1],
                         msg="the fallback must drop the schema, not resend it")
        self.assertTrue(any("format" in w for w in self.rec.warnings),
                        msg="the fallback must be logged where an operator can see it")

    def test_a_failed_fallback_still_raises(self):
        def responder(url, body, n):
            return FakeResponse(400, {"error": "nope"}, text='{"error":"nope"}',
                                is_error=True)

        ns = _load(self.rec, responder)
        with self.assertRaises(RuntimeError):
            asyncio.run(ns["get_llm_response"]("t", model="m", format=_FORMAT_SCHEMA))
        self.assertEqual(len(self.rec.posts), 2,
                         msg="one fallback attempt, not an unbounded retry")

    def test_an_http_error_without_format_is_not_retried(self):
        def responder(url, body, n):
            return FakeResponse(400, {"error": "nope"}, text='{"error":"nope"}',
                                is_error=True)

        ns = _load(self.rec, responder)
        with self.assertRaises(RuntimeError):
            asyncio.run(ns["get_llm_response"]("t", model="m"))
        self.assertEqual(len(self.rec.posts), 1)

    def test_extraction_threads_format_on_both_attempts(self):
        def responder(url, body, n):
            content = " A" * 40 if n == 1 else '["Anna Weber"]'
            return FakeResponse(200, {"message": {"content": content}})

        ns = _guard_ns(self.rec, responder)
        schema = {"type": "array", "items": {"type": "string"}}
        answer = asyncio.run(ns["get_extraction_response"]("t", model="m", format=schema))
        self.assertEqual(answer, '["Anna Weber"]')
        self.assertEqual(len(self.rec.posts), 2)
        for _url, body in self.rec.posts:
            self.assertEqual(body.get("format"), schema,
                             msg="the degenerate-retry sampling must keep the schema")


if __name__ == "__main__":
    unittest.main()
