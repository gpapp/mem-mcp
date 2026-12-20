"""The chat-with-data tab: presets, tool registry, job loop and routes."""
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
