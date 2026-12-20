"""The chat-with-data tab: presets, tool registry, job loop and routes."""
import asyncio
import unittest
from unittest import mock

import chat_manager
import common


class PresetTests(unittest.TestCase):
    def test_models_lists_only_configured_presets_in_order(self):
        with mock.patch.object(common, "TINY_MODEL", "tiny-a"), \
             mock.patch.object(common, "TINY_LLM_URL", "http://t"), \
             mock.patch.object(common, "SMALL_MODEL", ""), \
             mock.patch.object(common, "SMALL_LLM_URL", "http://s"), \
             mock.patch.object(common, "LARGE_MODEL", "large-a"), \
             mock.patch.object(common, "LARGE_LLM_URL", "http://l"):
            self.assertEqual([m["id"] for m in chat_manager.chat_models()], ["tiny", "large"])

    def test_resolve_preset_returns_model_and_url(self):
        with mock.patch.object(common, "SMALL_MODEL", "small-a"), \
             mock.patch.object(common, "SMALL_LLM_URL", "http://s"):
            self.assertEqual(chat_manager.resolve_preset("small"), ("small-a", "http://s"))

    def test_unknown_preset_is_a_value_error(self):
        with self.assertRaises(ValueError):
            chat_manager.resolve_preset("huge")

    def test_unconfigured_preset_is_a_value_error(self):
        with mock.patch.object(common, "SMALL_MODEL", ""):
            with self.assertRaises(ValueError):
                chat_manager.resolve_preset("small")


class RegistryTests(unittest.TestCase):
    def test_registry_is_exactly_the_six_read_only_tools(self):
        self.assertEqual(
            set(chat_manager.CHAT_TOOLS),
            {"search_facts", "diary_search_entries", "list_diary_entries",
             "get_fact_neighborhood", "stakeholder_roster", "client_timeline"},
        )

    def test_no_schema_exposes_scope_or_tuning_arguments(self):
        forbidden = {"client", "context", "clientId", "contextId", "limit",
                     "top_p", "names_only", "after", "before"}
        for tool in chat_manager.CHAT_TOOLS.values():
            self.assertFalse(forbidden & set(tool.parameters["properties"]), tool.name)

    def test_dispatch_drops_undeclared_arguments_and_server_scope_wins(self):
        captured = {}

        async def fake_search(**kwargs):
            captured.update(kwargs)
            return "results"

        scope = chat_manager.Scope(client_id="c1", client="Acme", context_id="p1", context="Web")
        result = asyncio.run(chat_manager.dispatch_tool(
            "search_facts",
            {"query": "q", "client": "Evil", "limit": 99, "top_p": 0.9},
            scope, {"search_facts": fake_search}))
        self.assertEqual(result, "results")
        self.assertEqual(captured["query"], "q")
        self.assertEqual(captured["client"], "Acme")
        self.assertEqual(captured["context"], "Web")
        self.assertEqual(captured["limit"], 5)
        self.assertNotIn("names_only", captured)

    def test_dispatch_unknown_tool_is_a_message(self):
        result = asyncio.run(chat_manager.dispatch_tool("delete_fact", {}, chat_manager.Scope(), {}))
        self.assertEqual(result, "Unknown tool: delete_fact.")

    def test_dispatch_turns_adapter_errors_into_text(self):
        async def broken(**kwargs):
            raise RuntimeError("neo4j down")

        result = asyncio.run(chat_manager.dispatch_tool(
            "search_facts", {"query": "q"}, chat_manager.Scope(), {"search_facts": broken}))
        self.assertIn("neo4j down", result)
