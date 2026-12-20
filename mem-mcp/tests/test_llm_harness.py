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


if __name__ == "__main__":
    unittest.main()
