"""
llm_harness.py - One conversation per LLM call.

Every caller in the app used to hand-roll its message list, its history and its
tool rounds, so each one could drift: a rewritten first message, a dropped tool
call, a retry that rebuilt the conversation differently. ``LLMCall`` owns one
conversation instead - the seeded messages, the tools it may use, the multi-turn
loop and its logging - and drives the single transport
(``common.get_llm_response``).

Two rules shape it:

* **The prefix is invariable.** The deployment runs llama.cpp behind
  llama-swap, which reuses a KV cache only when the request prefix is
  byte-identical. The harness therefore appends refreshed state as a new user
  message and never rewrites an earlier one.
* **One conversation id.** ``conversation_id`` is generated once per call and
  shared across retries (``reset()`` keeps it), so an LLM call and its tool
  rounds can be grepped together in the log.

This module is dependency-light: the standard library plus ``common``.
"""

import logging
import uuid

from common import get_llm_response

logger = logging.getLogger("mem.llm")


class LLMCall:
    """One LLM conversation: seed messages, settings and the run loop."""

    conversation_id: str
    messages: list

    def __init__(self, prompt, *, system="", model="", base_url="", options=None,
                 num_predict=0, tools=None, run_tool=None, refresh_prompt=None,
                 parse=None, response_format=None, history_seed=None,
                 label="", max_rounds=0, raise_tool_errors=(),
                 conversation_id=""):
        self.prompt = prompt
        self.system = system
        self.model = model
        self.base_url = base_url
        self.options = dict(options or {})
        self.num_predict = num_predict
        self.tools = list(tools) if tools else None
        self.run_tool = run_tool
        self.refresh_prompt = refresh_prompt
        self.parse = parse
        self.response_format = response_format
        self.label = label
        self.max_rounds = max_rounds
        self.raise_tool_errors = tuple(raise_tool_errors)
        self.conversation_id = conversation_id or uuid.uuid4().hex
        seed = []
        if system:
            seed.append({"role": "system", "content": system})
        seed.extend(dict(message) for message in history_seed or ())
        seed.append({"role": "user", "content": prompt})
        # The seed is kept separately from the live conversation so reset() can
        # rebuild it exactly - and so a caller's dicts are copied, never mutated.
        self._seed = seed
        self.messages = [dict(message) for message in self._seed]

    async def run(self, sampling=None) -> str:
        """Run one round and return the answer (parsed when a parser is set)."""
        message = await get_llm_response(
            self.prompt, model=self.model, base_url=self.base_url,
            num_predict=self.num_predict,
            options={**self.options, **(sampling or {})},
            history=list(self.messages), return_message=True,
            conversation_id=self.conversation_id,
            **({"label": self.label} if self.label else {}),
            **({"format": self.response_format}
               if self.response_format is not None else {}),
        )
        content = message.get("content") or ""
        return self.parse(content) if self.parse else content

    def reset(self) -> None:
        """Restore the seed conversation; the conversation id is kept."""
        self.messages = [dict(message) for message in self._seed]
