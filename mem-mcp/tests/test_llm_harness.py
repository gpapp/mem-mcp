"""Tests for the conversation harness (`core/llm_harness.py`).

Why these exist
---------------
Every LLM caller in the app hand-rolls its own message list, and the one real
tool loop lives inside live notes. The harness owns a single conversation so a
caller cannot drift: it seeds the messages once, never rewrites an earlier
message (the server's KV cache is keyed on the exact prompt prefix), and stamps
the conversation with an id that ties its LLM call and its tool rounds together
in the log.

These tests pin the core contract - one round, no tools: the message order the
model sees, the settings that reach the transport, the generated correlation id,
the copied seed, and the parse hook.

`llm_harness` imports `common`, which cannot be imported on a box with no
database driver (`common` itself imports qdrant and neo4j), so a stub `common`
is installed in `sys.modules` for the import and removed again afterwards - the
same trick `test_roster.py` uses. The transport is then replaced per test with
a fake, so nothing here touches the network.
"""

import asyncio
import json
import re
import sys
import types
import unittest
from unittest import mock


def _stub_common():
    """A `common` module good enough for `llm_harness` to import."""
    stub = types.ModuleType("common")
    stub._llm_harness_stub = True

    async def _unpatched(*args, **kwargs):  # pragma: no cover - guard
        raise AssertionError("the transport must be patched in every test")

    stub.get_llm_response = _unpatched
    sys.modules["common"] = stub


_previous_common = sys.modules.get("common")
_stub_common()
import llm_harness  # noqa: E402  (after the stub, by necessity)
if _previous_common is not None:
    sys.modules["common"] = _previous_common
else:
    sys.modules.pop("common", None)


class _FakeTransport:
    """Records every request and replays a scripted list of messages."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    async def __call__(self, prompt, **kwargs):
        self.calls.append({"prompt": prompt, **kwargs})
        return self.script.pop(0)


def _answer(content):
    return {"role": "assistant", "content": content}


class LLMCallCoreTests(unittest.TestCase):
    def _run(self, call, transport, sampling=None):
        with mock.patch.object(llm_harness, "get_llm_response", transport):
            return asyncio.run(call.run(sampling=sampling))

    def test_the_conversation_is_system_seed_then_prompt(self):
        transport = _FakeTransport([_answer("done")])
        call = llm_harness.LLMCall(
            "now", system="sys",
            history_seed=[{"role": "user", "content": "earlier"}])

        self._run(call, transport)

        self.assertEqual(transport.calls[0]["history"], [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "earlier"},
            {"role": "user", "content": "now"},
        ])
        self.assertIsNot(transport.calls[0]["history"], call.messages)

    def test_the_call_forwards_its_settings(self):
        transport = _FakeTransport([_answer("done")])
        call = llm_harness.LLMCall(
            "q", label="brief", num_predict=64, options={"num_ctx": 65536})

        self._run(call, transport, sampling={"temperature": 0.2})

        sent = transport.calls[0]
        self.assertEqual(sent["prompt"], "q")
        self.assertEqual(sent["label"], "brief")
        self.assertEqual(sent["num_predict"], 64)
        self.assertEqual(sent["options"],
                         {"num_ctx": 65536, "temperature": 0.2})
        self.assertTrue(sent["return_message"])
        self.assertNotIn("format", sent)
        self.assertNotIn("tools", sent)

    def test_provider_and_directive_settings_are_forwarded(self):
        transport = _FakeTransport([_answer("done")])
        call = llm_harness.LLMCall(
            "q", provider="openai", api_key="k", closed_label=True,
            speed=True, exact=True, irreversible=True, task="classification")

        self._run(call, transport)

        sent = transport.calls[0]
        self.assertEqual(sent["provider"], "openai")
        self.assertEqual(sent["api_key"], "k")
        self.assertTrue(sent["closed_label"])
        self.assertTrue(sent["speed"])
        self.assertTrue(sent["exact"])
        self.assertTrue(sent["irreversible"])
        self.assertEqual(sent["task"], "classification")

    def test_unset_route_and_directive_settings_are_not_forwarded(self):
        transport = _FakeTransport([_answer("done")])
        call = llm_harness.LLMCall("q")

        self._run(call, transport)

        sent = transport.calls[0]
        for key in ("provider", "api_key", "closed_label", "speed", "exact",
                    "irreversible", "task"):
            self.assertNotIn(key, sent)

    def test_the_timeout_is_forwarded_when_set(self):
        transport = _FakeTransport([_answer("done")])
        call = llm_harness.LLMCall("q", timeout=12.5)

        self._run(call, transport)

        self.assertEqual(transport.calls[0]["timeout"], 12.5)

    def test_no_timeout_is_sent_when_unset(self):
        # The transport's own default is the right budget for a background
        # call; only a caller with a shorter bound passes one.
        transport = _FakeTransport([_answer("done")])
        call = llm_harness.LLMCall("q")

        self._run(call, transport)

        self.assertNotIn("timeout", transport.calls[0])

    def test_the_response_format_is_forwarded_when_set(self):
        schema = {"type": "object", "properties": {"note": {"type": "string"}}}
        transport = _FakeTransport([_answer(json.dumps({"note": "n"}))])
        call = llm_harness.LLMCall("q", response_format=schema)

        self._run(call, transport)

        self.assertEqual(transport.calls[0]["format"], schema)

    def test_the_conversation_id_is_generated_and_forwarded(self):
        transport = _FakeTransport([_answer("done"), _answer("again")])
        call = llm_harness.LLMCall("q")

        self._run(call, transport)
        self._run(call, transport)

        self.assertRegex(call.conversation_id, re.compile(r"^[0-9a-f]{32}$"))
        self.assertEqual(transport.calls[0]["conversation_id"],
                         call.conversation_id)
        # The id belongs to the instance: a second run() must not regenerate it.
        self.assertEqual(transport.calls[1]["conversation_id"],
                         transport.calls[0]["conversation_id"])

    def test_a_supplied_conversation_id_is_kept(self):
        transport = _FakeTransport([_answer("done")])
        call = llm_harness.LLMCall("q", conversation_id="conv-1")

        self._run(call, transport)

        self.assertEqual(call.conversation_id, "conv-1")
        self.assertEqual(transport.calls[0]["conversation_id"], "conv-1")

    def test_the_seed_is_copied_not_mutated(self):
        seed = [{"role": "user", "content": "earlier"}]
        transport = _FakeTransport([_answer("done")])
        call = llm_harness.LLMCall("now", history_seed=seed)

        self._run(call, transport)

        self.assertEqual(seed, [{"role": "user", "content": "earlier"}])
        self.assertIsNot(call.messages[0], seed[0])

    def test_parse_is_applied_to_the_answer(self):
        transport = _FakeTransport([_answer("ok")])
        call = llm_harness.LLMCall("q", parse=lambda text: text.upper())

        self.assertEqual(self._run(call, transport), "OK")

    def test_a_missing_content_is_an_empty_answer(self):
        transport = _FakeTransport([{"role": "assistant"}])
        call = llm_harness.LLMCall("q")

        self.assertEqual(self._run(call, transport), "")

    def test_reset_restores_the_seed_and_keeps_the_id(self):
        transport = _FakeTransport([_answer("done")])
        call = llm_harness.LLMCall("now", history_seed=[
            {"role": "user", "content": "earlier"}])
        self._run(call, transport)
        conversation_id = call.conversation_id
        call.messages.append(_answer("a later turn"))

        call.reset()

        self.assertEqual(call.messages, [
            {"role": "user", "content": "earlier"},
            {"role": "user", "content": "now"},
        ])
        self.assertEqual(call.conversation_id, conversation_id)

    def test_the_last_round_usage_is_recorded(self):
        async def transport(*args, **kwargs):
            return {"role": "assistant", "content": "hi", "tool_calls": [],
                    "usage": {"prompt_tokens": 5, "answer_tokens": 2}}
        call = llm_harness.LLMCall(prompt="p")
        with mock.patch.object(llm_harness, "get_llm_response", transport):
            asyncio.run(call.run())
        self.assertEqual(call.usage, {"prompt_tokens": 5, "answer_tokens": 2})

    def test_a_message_without_usage_leaves_usage_empty(self):
        async def transport(*args, **kwargs):
            return {"role": "assistant", "content": "hi", "tool_calls": []}
        call = llm_harness.LLMCall(prompt="p")
        with mock.patch.object(llm_harness, "get_llm_response", transport):
            asyncio.run(call.run())
        self.assertEqual(call.usage, {})


class LLMCallToolLoopTests(unittest.TestCase):
    """The multi-turn loop: honor a tool call, append, log, and cap."""

    def _run(self, call, transport):
        with mock.patch.object(llm_harness, "get_llm_response", transport):
            return asyncio.run(call.run())

    @staticmethod
    def _tool_call(name="lookup", arguments="{}"):
        return {"function": {"name": name, "arguments": arguments}}

    def test_a_tool_call_is_honoured_and_appended(self):
        tool_call = self._tool_call(arguments='{"id": 1}')
        transport = _FakeTransport([
            {"role": "assistant", "content": "", "tool_calls": [tool_call]},
            _answer("done"),
        ])
        seen = []

        def run_tool(name, args):
            seen.append((name, args))
            return "fact body"

        call = llm_harness.LLMCall("q", run_tool=run_tool, max_rounds=1)

        self.assertEqual(self._run(call, transport), "done")

        self.assertEqual(seen, [("lookup", {"id": 1})])
        history = transport.calls[1]["history"]
        self.assertEqual(history[-2], {
            "role": "assistant", "content": "", "tool_calls": [tool_call]})
        self.assertEqual(history[-1], {"role": "tool", "content": "fact body"})

    def test_the_tools_reach_the_transport(self):
        tools = [{"type": "function", "function": {"name": "lookup"}}]
        transport = _FakeTransport([_answer("done")])
        call = llm_harness.LLMCall("q", tools=tools)

        self._run(call, transport)

        self.assertEqual(transport.calls[0]["tools"], tools)

    def test_the_prefix_is_never_rewritten(self):
        transport = _FakeTransport([
            {"role": "assistant", "content": "",
             "tool_calls": [self._tool_call()]},
            _answer("done"),
        ])
        snapshots = []

        async def snapshotting(prompt, **kwargs):
            # Serialize at call time: the recorded history shares its message
            # dicts with self.messages, so an in-place rewrite after the call
            # would otherwise be invisible to a shallow comparison.
            snapshots.append([json.dumps(message)
                              for message in kwargs["history"]])
            return await transport(prompt, **kwargs)

        call = llm_harness.LLMCall(
            "q", run_tool=lambda name, args: "body",
            refresh_prompt=lambda: "refreshed", max_rounds=1)

        with mock.patch.object(llm_harness, "get_llm_response", snapshotting):
            asyncio.run(call.run())

        first, second = snapshots
        self.assertEqual(second[:len(first)], first)
        self.assertEqual(json.loads(second[-1]),
                         {"role": "user", "content": "refreshed"})

    def test_an_async_tool_is_awaited(self):
        transport = _FakeTransport([
            {"role": "assistant", "content": "",
             "tool_calls": [self._tool_call()]},
            _answer("done"),
        ])

        async def run_tool(name, args):
            return "async body"

        call = llm_harness.LLMCall("q", run_tool=run_tool, max_rounds=1)

        self.assertEqual(self._run(call, transport), "done")
        self.assertEqual(transport.calls[1]["history"][-1],
                         {"role": "tool", "content": "async body"})

    def test_an_async_tool_failure_is_reported_or_raised(self):
        class StopTool(Exception):
            pass

        async def boom(name, args):
            raise ValueError("boom")

        transport = _FakeTransport([
            {"role": "assistant", "content": "",
             "tool_calls": [self._tool_call()]},
            _answer("done"),
        ])
        call = llm_harness.LLMCall("q", run_tool=boom, max_rounds=1)

        self.assertEqual(self._run(call, transport), "done")
        self.assertEqual(transport.calls[1]["history"][-1],
                         {"role": "tool", "content": "lookup failed: boom"})

        async def stop(name, args):
            raise StopTool("stop")

        transport = _FakeTransport([
            {"role": "assistant", "content": "",
             "tool_calls": [self._tool_call()]},
            _answer("done"),
        ])
        call = llm_harness.LLMCall(
            "q", run_tool=stop, raise_tool_errors=(StopTool,), max_rounds=1)

        with self.assertRaises(StopTool):
            self._run(call, transport)

    def test_every_tool_call_in_one_turn_is_appended_in_order(self):
        first = self._tool_call("first", '{"n": 1}')
        second = self._tool_call("second", '{"n": 2}')
        transport = _FakeTransport([
            {"role": "assistant", "content": "",
             "tool_calls": [first, second]},
            _answer("done"),
        ])
        seen = []

        def run_tool(name, args):
            seen.append((name, args))
            return f"{name} body"

        call = llm_harness.LLMCall("q", run_tool=run_tool, max_rounds=1)

        with self.assertLogs("mem.llm", "INFO") as logs:
            self.assertEqual(self._run(call, transport), "done")

        self.assertEqual(seen, [("first", {"n": 1}), ("second", {"n": 2})])
        self.assertEqual(transport.calls[1]["history"][-2:], [
            {"role": "tool", "content": "first body"},
            {"role": "tool", "content": "second body"},
        ])
        rounds = [line for line in logs.output if "args=" in line]
        self.assertEqual(len(rounds), 2)
        self.assertIn("tool first ", rounds[0])
        self.assertIn("tool second ", rounds[1])

    def test_an_empty_refresh_is_not_appended(self):
        transport = _FakeTransport([
            {"role": "assistant", "content": "",
             "tool_calls": [self._tool_call()]},
            _answer("done"),
        ])
        call = llm_harness.LLMCall(
            "q", run_tool=lambda name, args: "body",
            refresh_prompt=lambda: "", max_rounds=1)

        self._run(call, transport)

        self.assertEqual(transport.calls[1]["history"][-1],
                         {"role": "tool", "content": "body"})

    def test_invalid_tool_arguments_are_reported_to_the_model(self):
        transport = _FakeTransport([
            {"role": "assistant", "content": "",
             "tool_calls": [self._tool_call(arguments="not json")]},
            _answer("done"),
        ])
        seen = []
        call = llm_harness.LLMCall(
            "q", run_tool=lambda name, args: seen.append((name, args)),
            max_rounds=1)

        self.assertEqual(self._run(call, transport), "done")

        self.assertEqual(seen, [])
        self.assertEqual(
            transport.calls[1]["history"][-1],
            {"role": "tool",
             "content": "lookup: the arguments were not valid JSON"})

    def test_a_failing_tool_is_reported_unless_it_is_a_raise_type(self):
        class StopTool(Exception):
            pass

        transport = _FakeTransport([
            {"role": "assistant", "content": "",
             "tool_calls": [self._tool_call()]},
            _answer("done"),
        ])

        def boom(name, args):
            raise ValueError("boom")

        call = llm_harness.LLMCall("q", run_tool=boom, max_rounds=1,
                                   conversation_id="conv-fail")
        with self.assertLogs("mem.llm", "WARNING") as logs:
            self.assertEqual(self._run(call, transport), "done")
        self.assertEqual(transport.calls[1]["history"][-1],
                         {"role": "tool", "content": "lookup failed: boom"})
        self.assertIn("boom", "\n".join(logs.output))
        self.assertIn("conv-fail", "\n".join(logs.output))

        transport = _FakeTransport([
            {"role": "assistant", "content": "",
             "tool_calls": [self._tool_call()]},
            _answer("done"),
        ])

        def stop(name, args):
            raise StopTool("stop")

        call = llm_harness.LLMCall(
            "q", run_tool=stop, raise_tool_errors=(StopTool,), max_rounds=1)
        with self.assertRaises(StopTool):
            self._run(call, transport)

    def test_the_round_cap_returns_the_last_content(self):
        tool_call = self._tool_call()
        transport = _FakeTransport([
            {"role": "assistant", "content": "first",
             "tool_calls": [tool_call]},
            {"role": "assistant", "content": "last",
             "tool_calls": [tool_call]},
        ])
        call = llm_harness.LLMCall(
            "q", run_tool=lambda name, args: "body", max_rounds=1,
            conversation_id="conv-cap")

        with self.assertLogs("mem.llm", "INFO") as logs:
            self.assertEqual(self._run(call, transport), "last")
        self.assertEqual(len(transport.calls), 2)
        self.assertIn(
            "tool calls not executed (round cap reached): 1 conversation=conv-cap",
            "\n".join(logs.output))

        # A model tool call is not dropped silently when no executor is wired.
        transport = _FakeTransport([
            {"role": "assistant", "content": "only",
             "tool_calls": [tool_call]},
        ])
        call = llm_harness.LLMCall("q", max_rounds=1,
                                   conversation_id="conv-none")

        with self.assertLogs("mem.llm", "INFO") as logs:
            self.assertEqual(self._run(call, transport), "only")
        self.assertIn(
            "tool calls not executed (no tool runner): 1 conversation=conv-none",
            "\n".join(logs.output))

    def test_each_tool_round_is_logged_with_the_conversation_id(self):
        transport = _FakeTransport([
            {"role": "assistant", "content": "",
             "tool_calls": [self._tool_call(arguments='{"id": 1}')]},
            _answer("done"),
        ])
        call = llm_harness.LLMCall(
            "q", run_tool=lambda name, args: "fact body", max_rounds=1,
            conversation_id="conv-9")

        with self.assertLogs("mem.llm", "INFO") as logs:
            self._run(call, transport)

        output = "\n".join(logs.output)
        self.assertIn("lookup", output)
        self.assertIn("response=9 chars", output)
        self.assertIn("conv-9", output)

    def test_the_tool_callback_sees_each_executed_call(self):
        seen = []
        transport = _FakeTransport([
            {"role": "assistant", "content": "",
             "tool_calls": [self._tool_call(arguments='{"q": "x"}')]},
            _answer("done"),
        ])
        call = llm_harness.LLMCall(
            "q", run_tool=lambda name, args: "ok", max_rounds=1,
            on_tool=lambda name, args, result: seen.append((name, args, result)))

        self.assertEqual(self._run(call, transport), "done")
        self.assertEqual(seen, [("lookup", {"q": "x"}, "ok")])

    def test_the_tool_callback_sees_a_failing_tool(self):
        seen = []

        def boom(name, args):
            raise RuntimeError("nope")

        transport = _FakeTransport([
            {"role": "assistant", "content": "",
             "tool_calls": [self._tool_call()]},
            _answer("done"),
        ])
        call = llm_harness.LLMCall(
            "q", run_tool=boom, max_rounds=1,
            on_tool=lambda name, args, result: seen.append((name, result)))

        with self.assertLogs("mem.llm", "WARNING"):
            self._run(call, transport)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][0], "lookup")
        self.assertTrue(seen[0][1].startswith("lookup failed: "))

    def test_the_tool_callback_sees_invalid_json_arguments(self):
        seen = []
        transport = _FakeTransport([
            {"role": "assistant", "content": "",
             "tool_calls": [self._tool_call(arguments="not json")]},
            _answer("done"),
        ])
        call = llm_harness.LLMCall(
            "q", run_tool=lambda name, args: "ok", max_rounds=1,
            on_tool=lambda name, args, result: seen.append((name, args, result)))

        self._run(call, transport)
        self.assertEqual(
            seen, [("lookup", {}, "lookup: the arguments were not valid JSON")])

    def test_a_raising_callback_does_not_change_the_tool_result(self):
        def bad(name, args, result):
            raise RuntimeError("bad callback")

        transport = _FakeTransport([
            {"role": "assistant", "content": "",
             "tool_calls": [self._tool_call()]},
            _answer("done"),
        ])
        call = llm_harness.LLMCall(
            "q", run_tool=lambda name, args: "fact body", max_rounds=1,
            on_tool=bad)

        with self.assertLogs("mem.llm", "WARNING") as logs:
            result = self._run(call, transport)

        self.assertEqual(result, "done")
        self.assertEqual(transport.calls[1]["history"][-1],
                         {"role": "tool", "content": "fact body"})
        self.assertIn("bad callback", "\n".join(logs.output))


if __name__ == "__main__":
    unittest.main()
