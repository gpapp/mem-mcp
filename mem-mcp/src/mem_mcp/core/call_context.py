"""The vault user for in-process MCP tool calls.

MCP tools learn their user from HTTP headers. A chat job calls the same
functions inside the process, where there are no headers, so it sets this
ContextVar instead; `mcp_tools._current_user` checks it first.
"""
import contextvars
from typing import Optional

MCP_CALL_USER: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "mcp_call_user", default=None
)
