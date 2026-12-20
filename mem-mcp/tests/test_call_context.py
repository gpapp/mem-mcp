"""The in-process user bridge for MCP tool calls."""
import ast
import os
import unittest

from call_context import MCP_CALL_USER


def _source(*parts):
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(here, *parts), encoding="utf-8") as handle:
        return handle.read()


def _function_body(source, name):
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return ast.get_source_segment(source, node)
    raise AssertionError(f"{name} not found")


class CallContextTests(unittest.TestCase):
    def test_default_is_none(self):
        self.assertIsNone(MCP_CALL_USER.get())

    def test_set_and_reset_roundtrip(self):
        token = MCP_CALL_USER.set("alice")
        try:
            self.assertEqual(MCP_CALL_USER.get(), "alice")
        finally:
            MCP_CALL_USER.reset(token)
        self.assertIsNone(MCP_CALL_USER.get())

    def test_current_user_checks_the_bridge_before_headers(self):
        body = _function_body(_source("src", "mem_mcp", "api", "mcp_tools.py"), "_current_user")
        self.assertLess(body.index("MCP_CALL_USER.get()"), body.index("get_http_headers()"))
