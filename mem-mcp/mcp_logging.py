import time
import os
import logging
import re
from logging.handlers import RotatingFileHandler
import structlog
from functools import wraps
from typing import Any, Dict, Callable, Optional

from common import LOG_DIR, LOG_LEVEL

# Ensure logs directory exists
os.makedirs(LOG_DIR, exist_ok=True)
LOG_FILE = os.path.join(LOG_DIR, "mcp_tools.log")

# Configure standard logging handler for the file
mcp_logger = logging.getLogger("mcp.memory")
# Routine tool telemetry is logged at INFO (see log_mcp_interaction), and
# production runs at WARNING, so this logger/handler pair deliberately sits
# one level below LOG_LEVEL -- capped at WARNING, floored at INFO -- so the
# dedicated mcp_tools.log keeps its stats while the shared memory-vault.log
# (whose root handler stays at LOG_LEVEL) is not filled with them. An
# operator who sets LOG_LEVEL=ERROR still silences this file.
_MCP_LOG_LEVEL = min(LOG_LEVEL, logging.INFO) if LOG_LEVEL <= logging.WARNING else LOG_LEVEL
mcp_logger.setLevel(_MCP_LOG_LEVEL)


class _StripAnsiFilter(logging.Filter):
    """Keep terminal color escape sequences out of persistent log files."""

    _ANSI_ESCAPE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = self._ANSI_ESCAPE.sub("", record.msg)
        if record.args:
            record.args = tuple(
                self._ANSI_ESCAPE.sub("", arg) if isinstance(arg, str) else arg
                for arg in record.args
            )
        return True

# Only add handlers if they haven't been added yet (prevents duplication on re-imports)
if not any(isinstance(h, RotatingFileHandler) for h in mcp_logger.handlers):
    file_handler = RotatingFileHandler(LOG_FILE, maxBytes=10 * 1024 * 1024, backupCount=5)
    file_handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(name)s %(message)s'))
    file_handler.addFilter(_StripAnsiFilter())
    file_handler.setLevel(_MCP_LOG_LEVEL)
    mcp_logger.addHandler(file_handler)

# Configure structlog to use the standard library logging so messages reach the file handler
structlog.configure(
    processors=[
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.format_exc_info,
        structlog.processors.JSONRenderer() if os.getenv("LOG_JSON") else structlog.dev.ConsoleRenderer(colors=False),
    ],
    logger_factory=structlog.stdlib.LoggerFactory(),
    wrapper_class=structlog.stdlib.BoundLogger,
    cache_logger_on_first_use=True,
)

logger = structlog.get_logger("mcp.memory")

def _truncate_for_log(value, limit=500):
    """Bound one logged argument value, recursively.

    A diary save passes the whole entry body as an argument, and the old
    payload logged it verbatim -- tens of KB per call in a file whose job is
    usage stats. Strings (and anything nested in a dict/list) are cut at
    `limit` chars with the remainder counted; scalars pass through typed.
    """
    if isinstance(value, str):
        if len(value) <= limit:
            return value
        return value[:limit] + f"…[+{len(value) - limit} chars]"
    if isinstance(value, dict):
        return {k: _truncate_for_log(v, limit) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_truncate_for_log(v, limit) for v in value]
    return value


def log_mcp_interaction(
    tool_name: str,
    arguments: Dict[str, Any],
    result: Any = None,
    duration_ms: float = 0.0,
    error: Optional[str] = None,
    context: Optional[str] = None
):
    """
    Logs an MCP tool interaction with specific fields for refining 
    search queries, tool descriptions, and skill mapping.
    """
    # Detect "soft errors" where the tool returns an error message instead of raising
    is_soft_error = isinstance(result, str) and result.startswith("Error:")
    effective_success = error is None and not is_soft_error
    
    # If it's a soft error and no hard error was passed, use the result as the error message
    effective_error = error
    if is_soft_error and not effective_error:
        effective_error = result

    log_payload = {
        "mcp_event": "mcp_tool_execution",
        "tool": tool_name,
        "arguments": _truncate_for_log(arguments),
        "duration_ms": round(duration_ms, 2),
        "success": effective_success,
        "context_hint": context,
    }

    if result:
        # Truncate result for logs to avoid bloat while keeping enough for analysis
        log_payload["result_summary"] = str(result)[:500]
    
    if effective_error:
        log_payload["error"] = str(effective_error)

    # A successful call is routine telemetry, not a warning: at the old
    # WARNING level these lines were the single largest share of
    # memory-vault.log (over half of it), burying real warnings under
    # per-call stats. Failures stay WARNING here and in the shared log.
    if effective_success:
        logger.info("tool_use_stats", **log_payload)
    else:
        logger.warning("tool_use_stats", **log_payload)

def monitor_mcp_tool(tool_name: str, context_provider: Optional[Callable] = None):
    """Decorator for async MCP tool handlers."""
    def decorator(func: Callable):
        @wraps(func)
        async def wrapper(*args, **kwargs):
            start_time = time.perf_counter()
            ctx = context_provider() if context_provider else None
            try:
                res = await func(*args, **kwargs)
                duration = (time.perf_counter() - start_time) * 1000
                log_mcp_interaction(tool_name, kwargs, result=res, duration_ms=duration, context=ctx)
                return res
            except Exception as e:
                duration = (time.perf_counter() - start_time) * 1000
                log_mcp_interaction(tool_name, kwargs, error=str(e), duration_ms=duration, context=ctx)
                raise
        return wrapper
    return decorator