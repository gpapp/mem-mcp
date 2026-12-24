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

import inspect
import json
import logging
import uuid

from common import get_llm_response

logger = logging.getLogger("mem.llm")


class LLMCall:
    """One LLM conversation: seed messages, settings and the run loop."""

    conversation_id: str
    messages: list

    def __init__(self, prompt, *, system="", model="", base_url="", options=None,
                 num_predict=0, timeout=None, tools=None, run_tool=None,
                 refresh_prompt=None, parse=None, response_format=None,
                 history_seed=None, label="", max_rounds=0,
                 raise_tool_errors=(), conversation_id="", on_tool=None,
                 provider="", api_key="", closed_label=False, speed=False,
                 exact=False, irreversible=False, task=""):
        self.prompt = prompt
        self.system = system
        self.model = model
        self.base_url = base_url
        self.provider = provider
        self.api_key = api_key
        self.closed_label = closed_label
        self.speed = speed
        self.exact = exact
        self.irreversible = irreversible
        self.task = task
        self.options = dict(options or {})
        self.num_predict = num_predict
        self.timeout = timeout
        self.tools = list(tools) if tools else None
        self.run_tool = run_tool
        self.refresh_prompt = refresh_prompt
        self.parse = parse
        self.response_format = response_format
        self.label = label
        self.max_rounds = max_rounds
        self.raise_tool_errors = tuple(raise_tool_errors)
        self.conversation_id = conversation_id or uuid.uuid4().hex
        self.on_tool = on_tool
        self.usage = {}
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
        """Drive the conversation to a final answer, honoring tool calls.

        Each tool round appends the assistant turn and its tool results to the
        conversation and asks again; the loop is bounded by ``max_rounds`` extra
        rounds after the first call (mirroring ``_turns``' ``range(rounds + 1)``).
        When the cap is reached the last content is returned rather than looping
        forever on a model that keeps asking for tools.
        """
        rounds = max(0, int(self.max_rounds))
        for round_index in range(rounds + 1):
            message = await get_llm_response(
                self.prompt, model=self.model, base_url=self.base_url,
                num_predict=self.num_predict,
                options={**self.options, **(sampling or {})},
                history=list(self.messages), return_message=True,
                conversation_id=self.conversation_id,
                **({"label": self.label} if self.label else {}),
                **({"timeout": self.timeout} if self.timeout is not None else {}),
                **({"format": self.response_format}
                   if self.response_format is not None else {}),
                **({"tools": self.tools} if self.tools else {}),
                **({"provider": self.provider} if self.provider else {}),
                **({"api_key": self.api_key} if self.api_key else {}),
                **({"closed_label": True} if self.closed_label else {}),
                **({"speed": True} if self.speed else {}),
                **({"exact": True} if self.exact else {}),
                **({"irreversible": True} if self.irreversible else {}),
                **({"task": self.task} if self.task else {}),
            )
            usage = message.get("usage") if isinstance(message, dict) else None
            if usage:
                self.usage = dict(usage)
            calls = message.get("tool_calls") or []
            if calls and self.run_tool is not None and round_index < rounds:
                self.messages.append({
                    "role": "assistant",
                    "content": message.get("content") or "",
                    "tool_calls": calls,
                })
                for call in calls:
                    self.messages.append({
                        "role": "tool",
                        "content": await self._run_tool_call(call),
                    })
                if self.refresh_prompt is not None:
                    refreshed = self.refresh_prompt()
                    if isinstance(refreshed, str) and refreshed:
                        self.messages.append(
                            {"role": "user", "content": refreshed})
                continue
            if calls:
                # Never drop a call silently: say why it was not executed.
                reason = ("round cap reached" if round_index >= rounds
                          else "no tool runner")
                logger.info(
                    "tool calls not executed (%s): %d conversation=%s",
                    reason, len(calls), self.conversation_id)
            content = message.get("content") or ""
            return self.parse(content) if self.parse else content
        return ""  # pragma: no cover - the loop always returns inside

    async def _run_tool_call(self, call) -> str:
        """Execute one tool call and render its result for the model.

        A tool the model asked for is never dropped: bad arguments and a tool
        that raises are reported back as the tool result, so the model can
        recover. Only ``raise_tool_errors`` types (and cancellation, which is
        not an ``Exception``) stop the round.
        """
        function = (call or {}).get("function") or {}
        name = str(function.get("name") or "").strip()
        raw = function.get("arguments")
        if isinstance(raw, str):
            try:
                args = json.loads(raw) if raw.strip() else {}
            except (ValueError, TypeError):
                result = f"{name}: the arguments were not valid JSON"
                self._log_tool(name, raw, result)
                self._notify_tool(name, {}, result)
                return result
        elif isinstance(raw, dict):
            args = raw
        else:
            args = {}
        if not isinstance(args, dict):
            args = {}
        try:
            result = self.run_tool(name, args)
            if inspect.isawaitable(result):
                result = await result
        except self.raise_tool_errors:
            raise
        except Exception as exc:  # noqa: BLE001 -- the model is told, not crashed
            logger.warning("llm harness: tool %s failed: %s conversation=%s",
                           name, exc, self.conversation_id)
            result = f"{name} failed: {exc}"
        if not isinstance(result, str):
            result = str(result)
        self._log_tool(name, args, result)
        self._notify_tool(name, args, result)
        return result

    def _log_tool(self, name, args, result) -> None:
        """One INFO line per tool round, carrying the conversation id."""
        try:
            shown_args = json.dumps(args, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            shown_args = str(args)
        if len(shown_args) > 200:
            shown_args = shown_args[:200] + "..."
        shown = result
        # Tool responses can be whole fact bodies; the line keeps the head and
        # always states the true size, so a long response stays identifiable.
        if len(shown) > 500:
            shown = shown[:500] + "..."
        logger.info("tool %s args=%s response=%d chars: %s conversation=%s",
                    name, shown_args, len(result), shown, self.conversation_id)

    def _notify_tool(self, name, args, result) -> None:
        """Hand one executed tool call to the caller's progress callback.

        Progress reporting never changes the round: a callback that raises is
        logged and the tool result stands.
        """
        if not self.on_tool:
            return
        try:
            self.on_tool(name, args, result)
        except Exception as exc:  # noqa: BLE001 -- progress must not break a round
            logger.warning(
                "llm harness: tool progress callback failed for %s: %s", name, exc)

    def reset(self) -> None:
        """Restore the seed conversation; the conversation id is kept."""
        self.messages = [dict(message) for message in self._seed]
        self.usage = {}
