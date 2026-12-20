"""Chat with your data: read-only tool registry, model presets and the job loop."""

import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Mapping, Optional

logger = logging.getLogger("memory-vault")

PRESETS = (
    ("tiny", "Tiny - fastest"),
    ("small", "Small - balanced"),
    ("large", "Large - most capable"),
)


def _preset_config() -> dict:
    import common
    return {
        "tiny": (common.TINY_MODEL, common.TINY_LLM_URL),
        "small": (common.SMALL_MODEL, common.SMALL_LLM_URL),
        "large": (common.LARGE_MODEL, common.LARGE_LLM_URL),
    }


def chat_models() -> list[dict]:
    config = _preset_config()
    return [
        {"id": preset, "label": label, "model": config[preset][0]}
        for preset, label in PRESETS
        if config[preset][0] and config[preset][1]
    ]


def resolve_preset(preset: str) -> tuple[str, str]:
    if preset not in dict(PRESETS):
        raise ValueError(f"Unknown model preset: {preset}")
    model, base_url = _preset_config()[preset]
    if not model or not base_url:
        raise ValueError(f"Model preset '{preset}' is not configured.")
    return model, base_url


@dataclass(frozen=True)
class Scope:
    client_id: Optional[str] = None
    context_id: Optional[str] = None
    client: Optional[str] = None
    context: Optional[str] = None


@dataclass(frozen=True)
class ChatTool:
    name: str
    description: str
    parameters: dict
    adapter: Callable[[dict, Scope, Mapping[str, Any]], Awaitable[str]]


async def _search_facts(args, scope, fns):
    return await fns["search_facts"](
        query=args["query"], category=args.get("category"), limit=5, top_p=0.5,
        client=scope.client, context=scope.context, person=args.get("person"))


async def _not_implemented(args, scope, fns):
    raise NotImplementedError("adapter lands in the next task")


CHAT_TOOLS = {
    "search_facts": ChatTool(
        name="search_facts",
        description=("Search memory records (facts) by meaning. The server applies the "
                     "selected client and project: they are prioritised, never excluded."),
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "category": {"type": "string"},
                "person": {"type": "string"},
            },
            "required": ["query"],
        },
        adapter=_search_facts,
    ),
    "diary_search_entries": ChatTool(
        name="diary_search_entries",
        description="Search diary entries by meaning. The server applies the selected client and project.",
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "person": {"type": "string"},
            },
            "required": ["query"],
        },
        adapter=_not_implemented,
    ),
    "list_diary_entries": ChatTool(
        name="list_diary_entries",
        description=("List diary entries in a time range (default: the last 30 days), newest first. "
                     "Only entries inside the selected scope are returned when a scope is selected."),
        parameters={
            "type": "object",
            "properties": {
                "fromTs": {"type": "string"},
                "toTs": {"type": "string"},
            },
            "required": [],
        },
        adapter=_not_implemented,
    ),
    "get_fact_neighborhood": ChatTool(
        name="get_fact_neighborhood",
        description="Explore the facts connected to one fact id. The root fact must be inside the selected scope.",
        parameters={
            "type": "object",
            "properties": {
                "factId": {"type": "string"},
                "depth": {"type": "integer"},
            },
            "required": ["factId"],
        },
        adapter=_not_implemented,
    ),
    "stakeholder_roster": ChatTool(
        name="stakeholder_roster",
        description="The stakeholder roster of the selected client. Requires a selected client.",
        parameters={"type": "object", "properties": {}, "required": []},
        adapter=_not_implemented,
    ),
    "client_timeline": ChatTool(
        name="client_timeline",
        description="A chronological timeline of the selected client's activity. Requires a selected client.",
        parameters={"type": "object", "properties": {}, "required": []},
        adapter=_not_implemented,
    ),
}


def tool_schemas() -> list[dict]:
    return [
        {"type": "function",
         "function": {"name": tool.name, "description": tool.description,
                      "parameters": tool.parameters}}
        for tool in CHAT_TOOLS.values()
    ]


async def dispatch_tool(name: str, args: dict, scope: Scope, fns: Mapping[str, Any]) -> str:
    tool = CHAT_TOOLS.get(name)
    if tool is None:
        return f"Unknown tool: {name}."
    raw = args if isinstance(args, dict) else {}
    allowed = set(tool.parameters.get("properties") or {})
    filtered = {key: value for key, value in raw.items() if key in allowed}
    try:
        return await tool.adapter(filtered, scope, fns)
    except Exception as exc:
        logger.exception("Chat tool %s failed", name)
        return f"Tool {name} failed: {exc}"
