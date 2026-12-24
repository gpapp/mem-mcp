"""
common.py – Shared configuration, logging, DB clients, and common helpers.
"""

from typing import Any, List, Optional
import os
import json
import re
import uuid
import time
import socket
import secrets
import logging
import base64
import httpx
import numpy as np
import asyncio
import re
from datetime import datetime
from pathlib import Path
from logging.handlers import RotatingFileHandler

import status_monitor


def _load_env_file() -> None:
    """Load the repository .env for direct local server launches.

    Explicit process environment variables win over values in the file, which
    keeps Docker Compose and production deployments authoritative.
    """
    candidates = [Path.cwd() / ".env", Path(__file__).resolve().parents[4] / ".env"]
    env_path = next((path for path in candidates if path.is_file()), None)
    if env_path is None:
        return

    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            os.environ.setdefault(key, value)


_load_env_file()

LOG_LEVEL_NAME = os.getenv("LOG_LEVEL") or "INFO"
LOG_LEVEL = getattr(logging, LOG_LEVEL_NAME.upper(), logging.INFO)
LOG_DIR = os.getenv("LOG_DIR") or str(Path(__file__).resolve().parents[4] / "logs")
os.makedirs(LOG_DIR, exist_ok=True)

# Savepoints live beside the logs so a single volume mount covers both. In the
# container LOG_DIR is /app/logs, which puts backups at /app/backup; locally it
# lands next to the repo's logs/ directory.
BACKUP_DIR = os.getenv("MEM_BACKUP_DIR") or os.path.join(os.path.dirname(LOG_DIR), "backup")
os.makedirs(BACKUP_DIR, exist_ok=True)


# ---------------------------------------------------------------------------
# Maintenance lock
#
# Reclassification and backup/restore both rewrite large parts of the graph. Run
# them concurrently and the two jobs interleave their writes, so a restore can
# resurrect links a reclassify just deleted (or the reverse). One owner per user
# at a time; the holder releases in a finally block.
# ---------------------------------------------------------------------------
_MAINTENANCE_OWNERS: dict = {}


def claim_maintenance(user_id: str, operation: str) -> bool:
    """Take the maintenance lock for a user. False if another job holds it."""
    if _MAINTENANCE_OWNERS.get(user_id):
        return False
    _MAINTENANCE_OWNERS[user_id] = operation
    return True


def release_maintenance(user_id: str) -> None:
    _MAINTENANCE_OWNERS.pop(user_id, None)


def current_maintenance(user_id: str) -> Optional[str]:
    return _MAINTENANCE_OWNERS.get(user_id)


def active_maintenance() -> dict:
    """Every user currently running a maintenance job, mapped to the operation.

    A scheduled backup is vault-wide but the lock is per-user, so it cannot
    simply take the lock: it has to check that no user is mid-reclassify.
    """
    return dict(_MAINTENANCE_OWNERS)



class _StripAnsiFilter(logging.Filter):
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

# Session secret – must be set via environment (e.g., Docker). No fallback.
import sessions

SESSION_SECRET = os.getenv("MEM_SESSION_SECRET")
# SESSION_SECRET defined earlier with strict environment check
if not SESSION_SECRET:
    raise RuntimeError("MEM_SESSION_SECRET is not set in environment. Please set it to a stable secret.")

from qdrant_client import AsyncQdrantClient
from qdrant_client.models import (
    Distance, VectorParams
)
from neo4j import GraphDatabase

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
root_logger = logging.getLogger()
root_logger.setLevel(LOG_LEVEL)
if not root_logger.handlers:
    logging.basicConfig(level=LOG_LEVEL)
for handler in root_logger.handlers:
    handler.setLevel(LOG_LEVEL)

if not any(isinstance(handler, RotatingFileHandler) and handler.name == "memory-vault-file"
           for handler in root_logger.handlers):
    file_handler = RotatingFileHandler(
        os.path.join(LOG_DIR, "memory-vault.log"),
        maxBytes=10 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.name = "memory-vault-file"
    file_handler.setLevel(LOG_LEVEL)
    file_handler.addFilter(_StripAnsiFilter())
    file_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    root_logger.addHandler(file_handler)

logger = logging.getLogger("memory-vault")
logger.setLevel(LOG_LEVEL)
logging.getLogger("mcp").setLevel(LOG_LEVEL)

# Per-query search ranking audit log. Deliberately independent of LOG_LEVEL:
# production runs at WARNING, which would otherwise silence the only data that
# shows how search actually ranked a query after a deploy.
search_logger = logging.getLogger("mem.search")
search_logger.setLevel(logging.INFO)
search_logger.propagate = False
if not any(getattr(h, "name", None) == "search-stats-file" for h in search_logger.handlers):
    _search_handler = RotatingFileHandler(
        os.path.join(LOG_DIR, "search_stats.log"),
        maxBytes=10 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    _search_handler.name = "search-stats-file"
    _search_handler.setLevel(logging.INFO)
    _search_handler.addFilter(_StripAnsiFilter())
    _search_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    search_logger.addHandler(_search_handler)


def log_search_stats(**fields) -> None:
    """Record one line of per-query search ranking data to search_stats.log."""
    search_logger.info("search_stats %s", json.dumps(fields, default=str))


# Per-call model traffic statistics. Independent of LOG_LEVEL for the same
# reason as search_stats.log: production runs at WARNING, where the routine
# request/response lines are INFO and therefore invisible -- so request volume
# by model and outcome would otherwise be unrecoverable after the fact.
llm_stats_logger = logging.getLogger("mem.llm")
llm_stats_logger.setLevel(logging.INFO)
llm_stats_logger.propagate = False
if not any(getattr(h, "name", None) == "llm-stats-file" for h in llm_stats_logger.handlers):
    _llm_handler = RotatingFileHandler(
        os.path.join(LOG_DIR, "llm_stats.log"),
        maxBytes=10 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    _llm_handler.name = "llm-stats-file"
    _llm_handler.setLevel(logging.INFO)
    _llm_handler.addFilter(_StripAnsiFilter())
    _llm_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    llm_stats_logger.addHandler(_llm_handler)


def log_llm_stats(**fields) -> None:
    """Record one line of per-call chat traffic to llm_stats.log."""
    llm_stats_logger.info("llm_stats %s", json.dumps(fields, default=str))


class _BenignScopeNotificationFilter(logging.Filter):
    """Drop expected Neo4j UNRECOGNIZED notifications for optional schema.

    The Client/Context labels and FOR_CLIENT/IN_CONTEXT relationship types only
    materialize once the first such node/relationship is created (via migration
    or client-scoped writes). OPTIONAL MATCH over not-yet-existing schema is
    valid and simply matches nothing — the 01N50/01N51 warnings are noise until
    then. The 01G11 null-elimination notice from collect() over the optional
    scope match is likewise expected. Gated on both the status code and our
    identifiers so genuine schema warnings for anything else still surface.

    The same applies to properties that are only written when they have a
    value: a ``Deliverable`` keeps ``kind``/``deliveredAt`` absent until one is
    set, and ``Transcription.reconstructedNoteChanges`` until pending note
    corrections exist. Every read coalesces them, so 01N52 for exactly these
    names is noise, not a typo.
    """
    # Both backticked (notification descriptions) and colon-prefixed (raw query
    # text, e.g. "(c:Client" / "[:HAS_CONTEXT]") forms are matched.
    _SUPPRESSED = ("`Context`", "`Client`", "`IN_CONTEXT`", "`FOR_CLIENT`", "`HAS_CONTEXT`",
                   ":Client", ":Context", ":IN_CONTEXT", ":FOR_CLIENT", ":HAS_CONTEXT")
    _ABSENT_BY_DESIGN = ("`kind`", "`deliveredAt`", "`reconstructedNoteChanges`")

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True
        if "01N52" in msg:
            return not any(s in msg for s in self._ABSENT_BY_DESIGN)
        if "01N50" in msg or "01N51" in msg or "01G11" in msg:
            return not any(s in msg for s in self._SUPPRESSED)
        return True


logging.getLogger("neo4j.notifications").addFilter(_BenignScopeNotificationFilter())

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
QDRANT_URL     = os.getenv("MEM_QDRANT_URL",      "http://qdrant:6333")
NEO4J_URL      = os.getenv("MEM_NEO4J_URL",       "bolt://neo4j:7687")
NEO4J_USER     = os.getenv("MEM_NEO4J_USER",      "neo4j")
NEO4J_PASS     = os.getenv("MEM_NEO4J_PASSWORD",  "password")

# LLM endpoints. One default URL for everything; large can point at a different
# server (e.g. Strata) via MEM_LARGE_LLM_URL. Tiny/small default to MEM_LLM_URL.
OLLAMA_URL      = os.getenv("MEM_LLM_URL",         os.getenv("MEM_EMBEDDER_URL", "http://ollama:11434"))
TINY_LLM_URL    = os.getenv("MEM_TINY_LLM_URL")  or OLLAMA_URL
SMALL_LLM_URL   = os.getenv("MEM_SMALL_LLM_URL") or OLLAMA_URL
LARGE_LLM_URL   = os.getenv("MEM_LARGE_LLM_URL") or OLLAMA_URL
TINY_PROVIDER  = (os.getenv("MEM_TINY_PROVIDER")  or "ollama").strip().lower()
SMALL_PROVIDER = (os.getenv("MEM_SMALL_PROVIDER") or "ollama").strip().lower()
LARGE_PROVIDER = (os.getenv("MEM_LARGE_PROVIDER") or "ollama").strip().lower()
TINY_API_KEY  = os.getenv("MEM_TINY_API_KEY")  or ""
SMALL_API_KEY = os.getenv("MEM_SMALL_API_KEY") or ""
LARGE_API_KEY = os.getenv("MEM_LARGE_API_KEY") or ""

def _opt_float(name):
    v = os.getenv(name)
    if v is None or str(v).strip() == "": return None
    try: return float(v)
    except Exception: return None

def _opt_int(name):
    v = os.getenv(name)
    if v is None or str(v).strip() == "": return None
    try: return int(v)
    except Exception: return None

LARGE_TEMPERATURE = _opt_float("MEM_LARGE_TEMPERATURE")
LARGE_TOP_P = _opt_float("MEM_LARGE_TOP_P")
LARGE_MAX_TOKENS = _opt_int("MEM_LARGE_MAX_TOKENS")


def _normalize_reasoning_effort(raw) -> str:
    """Map MEM_LARGE_REASONING_EFFORT to the values the chat template accepts.

    Strata's qwen4 template accepts only xhigh, high, low and off and raises on
    anything else, so the OpenAI-style aliases (none, minimal, medium, max) are
    mapped to the nearest supported value instead of being sent and rejected.
    Unknown values are omitted so the template's own default (high) applies.
    """
    aliases = {
        "none": "off",
        "off": "off",
        "minimal": "low",
        "low": "low",
        "medium": "low",
        "high": "high",
        "xhigh": "xhigh",
        "max": "xhigh",
    }
    return aliases.get((raw or "").strip().lower(), "")


# Thinking budget for OpenAI-compatible large models. llama.cpp-style chat
# templates map reasoning_effort (off, low, high, xhigh on Strata) to a
# thinking budget and default to high when the field is absent. Empty sends
# nothing (for servers that reject the field).
LARGE_REASONING_EFFORT = _normalize_reasoning_effort(
    os.getenv("MEM_LARGE_REASONING_EFFORT", "low"))

EMBED_MODEL = os.getenv("MEM_EMBEDDER_MODEL", "nomic-embed-text")
# Chat model tiers (see docs/critical-config.md): tiny=extraction,
# small=classification/formatting, large=merge+live note synthesis/reconstruction.
TINY_MODEL  = os.getenv("MEM_TINY_MODEL")  or "granite3.3:2b"
SMALL_MODEL = os.getenv("MEM_SMALL_MODEL") or TINY_MODEL
LARGE_MODEL = os.getenv("MEM_LARGE_MODEL") or SMALL_MODEL

# Local LLM server directives (the server host owns the full document):
#   input <= ~2K tokens AND closed-label classification / normalization
#       -> Granite 3.3 2B (temperature 0.2, strict schema, validate + escalate)
#   short context AND speed matters AND factual fidelity is not critical
#       -> Gemma 4 E2B (temperature 1.0 / top_p 0.95 / top_k 64)
#   long document (>8K tokens), exact numbers/names, restructuring,
#   multi-turn conversation, or any tool use
#       -> Qwen4-35B-A3B Compact (Strata, 128K ctx,
#          temperature 1.0 / top_p 0.95 / top_k 20)
#   any validation failure or low confidence
#       -> escalate one tier up (tiny -> small -> large)
#   irreversible actions
#       -> always Qwen4, plus human or tool verification
# The wrapper uses the server's own model card sampling first, then this table
# as the fallback when a card recommends nothing (Granite 3.3 is silent), and
# routes any tool/multi-turn/long/exact/irreversible call to the large model.
LLM_DIRECTIVE_TIERS = ("tiny", "small", "large")
LLM_DIRECTIVE_TINY_MAX_TOKENS = 2000
LLM_DIRECTIVE_LARGE_MIN_TOKENS = 8000
LLM_DIRECTIVE_CHARS_PER_TOKEN = 3
LLM_DIRECTIVE_SAMPLING = (
    (("granite3.3", "granite-3.3", "granite3_3"), {"temperature": 0.2}),
    (("gemma-4-e2b", "gemma4:e2b", "gemma4-e2b"),
     {"temperature": 1.0, "top_p": 0.95, "top_k": 64}),
    (("qwen4", "qwen-4"), {"temperature": 1.0, "top_p": 0.95, "top_k": 20}),
)


def _llm_directive_sampling(model):
    """The server directive's sampling for a model family, if it names one."""
    name = str(model or "").lower()
    for needles, options in LLM_DIRECTIVE_SAMPLING:
        if any(needle in name for needle in needles):
            return dict(options)
    if "gemma" in name and "e2b" in name:
        return {"temperature": 1.0, "top_p": 0.95, "top_k": 64}
    return {}


def estimate_llm_tokens(prompt, system="", history=None):
    """Rough token count from characters (~3 chars/token, the merge ratio)."""
    total = len(str(prompt or "")) + len(str(system or ""))
    for msg in history or []:
        if isinstance(msg, dict):
            content = msg.get("content")
            if isinstance(content, list):
                for part in content:
                    if isinstance(part, dict):
                        total += len(str(part.get("text") or part.get("content") or ""))
                    else:
                        total += len(str(part))
            else:
                total += len(str(content or ""))
        else:
            total += len(str(msg))
    if total <= 0:
        return 0
    return max(1, (total + LLM_DIRECTIVE_CHARS_PER_TOKEN - 1) // LLM_DIRECTIVE_CHARS_PER_TOKEN)


def plan_llm_tier(prompt, system="", history=None, tools=None, closed_label=False,
                  speed=False, exact=False, irreversible=False, task=""):
    """Choose tiny/small/large for a call according to the server directives."""
    task_name = str(task or "").strip().lower().replace("-", "_")
    if irreversible or tools or exact or task_name in {
        "tool", "tools", "tool_use", "restructure", "restructuring",
        "exact", "exact_names",
    }:
        return "large"
    user_turns = 0
    for msg in history or []:
        if isinstance(msg, dict):
            role = str(msg.get("role") or "").lower()
            if role in ("assistant", "tool"):
                return "large"
            if role == "user":
                user_turns += 1
    if user_turns > 1:
        return "large"
    tokens = estimate_llm_tokens(prompt, system, history)
    if tokens > LLM_DIRECTIVE_LARGE_MIN_TOKENS:
        return "large"
    closed_task = task_name in {
        "classification", "normalization", "normalise", "normalize",
        "closed_label",
    }
    if tokens <= LLM_DIRECTIVE_TINY_MAX_TOKENS and (closed_label or closed_task):
        return "tiny"
    return "small"


def next_llm_tier(tier):
    tier = str(tier or "").strip().lower()
    if tier == "tiny":
        return "small"
    if tier == "small":
        return "large"
    return ""


def _llm_tier_route(tier):
    tier = str(tier or "").strip().lower()
    if tier == "tiny":
        return TINY_MODEL, TINY_LLM_URL, TINY_PROVIDER, TINY_API_KEY
    if tier == "small":
        return SMALL_MODEL, SMALL_LLM_URL, SMALL_PROVIDER, SMALL_API_KEY
    if tier == "large":
        return LARGE_MODEL, LARGE_LLM_URL, LARGE_PROVIDER, LARGE_API_KEY
    return "", "", "", ""


def _llm_tier_of_model(model):
    name = str(model or "")
    if not name:
        return ""
    for tier, known in (("tiny", TINY_MODEL), ("small", SMALL_MODEL),
                        ("large", LARGE_MODEL)):
        if name == known:
            return tier
    return ""
# The 4 GB card is shared with asr-mcp. Evicting the live model when recording
# starts is what keeps the transcriber resident; the cost is a cold load at the
# next pause. Set to 0 when the host has enough VRAM for both.
LIVE_UNLOAD_ON_RECORD = os.getenv("MEM_LIVE_UNLOAD_ON_RECORD", "1") == "1"
# Let note summarisation run concurrently with an active recording session and
# keep both the live and ASR models resident. Requires VRAM headroom for both
# (16-24 GB cards); 0 keeps the audio-first gate that preempts jobs and evicts
# the live model when recording starts (4-8 GB cards).
LIVE_BACKGROUND_SUMMARIZE = os.getenv("MEM_LIVE_BACKGROUND_SUMMARIZE", "0") == "1"
# Debug aid for "the recogniser does not hear me": keep the PCM forwarded to
# asr-mcp as listenable WAV files under LOG_DIR. Off by default -- it grows
# with the length of every recording.
LIVE_SAVE_AUDIO = os.getenv("MEM_LIVE_SAVE_AUDIO", "0") == "1"
# High-pass cutoff applied to the microphone audio before it is forwarded to
# asr-mcp. 0 disables it. A bass-heavy capture chain can leave almost all
# energy below 200 Hz, which Silero rejects as non-speech even though a human
# hears clear speech; 150-200 Hz measured as the range that lifts it over the
# gate (see docs/live-notes.md).
LIVE_HIGHPASS_HZ = _opt_float("MEM_LIVE_HIGHPASS_HZ") or 0.0
# Set MEM_SCOPE_BACKFILL=0 to skip the LLM scope backfill pass at startup.
SCOPE_BACKFILL_ENABLED = os.getenv("MEM_SCOPE_BACKFILL", "1") == "1"
SCOPE_BACKFILL_CONCURRENCY = int(os.getenv("MEM_SCOPE_CONCURRENCY", "3"))
HTTP_TIMEOUT    = float(os.getenv("MEM_HTTP_TIMEOUT", "300.0"))
# Read timeout for a single Ollama /api/chat call. This is deliberately its own
# knob rather than reusing HTTP_TIMEOUT: a chat is the one call that can take
# minutes of wall clock, because it is CPU inference on a small model with no
# GPU, and it scales with the prompt. The old hardcoded 60s cut reclassification
# off mid-window -- one window's LLM call was measured taking 46s for a 4420-char
# prompt, so a merely slow host turned into a 503 with nothing logged. Connect
# stays short so a genuinely dead Ollama fails fast instead of burning 5 minutes.
LLM_CONNECT_TIMEOUT = float(os.getenv("MEM_LLM_CONNECT_TIMEOUT", "10.0"))
LLM_TIMEOUT    = float(os.getenv("MEM_LLM_TIMEOUT", "300.0"))
# The search-rewrite call sits between the user and their results, so it keeps a
# short budget: a rewrite that takes two minutes is worse than no rewrite, because
# the query is already good enough to search with. The background passes
# (classification, extraction, merge drafts) get the full LLM_TIMEOUT instead.
SEARCH_LLM_TIMEOUT = float(os.getenv("MEM_SEARCH_LLM_TIMEOUT", "45.0"))
# Per-request Ollama residency hint. Every chat call refreshes how long its model
# stays loaded, so the tiny/small models stay warm for simple follow-up tasks
# instead of paying a cold load (9-20s) after each idle gap. Empty omits the
# field (server default); "-1" keeps the model resident indefinitely.
LLM_KEEP_ALIVE = os.getenv("MEM_LLM_KEEP_ALIVE", "30m").strip()
# How much of each prompt and answer is written to the chat log line. The whole
# request and the whole answer used to be unrecoverable -- only the character
# *counts* were logged, so a mis-scoped or hallucinating answer could not be
# inspected after the fact without reproducing it. Set to 0 to log sizes only;
# note that this writes meeting content and entry text to the log file, which is
# worth knowing if the vault holds anything you would not want at rest there.
LLM_LOG_CHARS = max(0, int(os.getenv("MEM_LLM_LOG_CHARS", "1000")))
BASE_URL       = os.getenv("BASE_URL",            "").rstrip("/")
# asr-mcp runs on its own compose network and publishes 8087 on the host, so
# `host.docker.internal` is the path between the containers (see the
# `extra_hosts` entry in docker-compose.yml). The public nginx route is a
# fallback for a deployment that has not added it.
ASR_WS_URL     = (os.getenv("MEM_ASR_WS_URL")
                  or "ws://host.docker.internal:8087/api/asr/ws/stream")

COLLECTION_NAME  = "ea_memories"
DIARY_COLLECTION = "ea_diary"


SESSION_MAX_AGE = 30 * 24 * 60 * 60  # 30 days in seconds

# The one account allowed to reach the Service tab: model unload, backup and
# restore, reclassification and deduplication. Every one of those is vault-wide
# or server-wide rather than per-user -- a restore overwrites the whole vault,
# a reclassify rewrites every client assignment -- so they are gated on a
# single configured name rather than on "whoever is logged in". Empty means
# nobody is admin and the tab is not rendered at all.
ADMIN_USER = os.getenv("MEM_ADMIN_USER") or ""


def is_admin_user(user: str) -> bool:
    """Whether `user` is the configured admin.

    A constant-time comparison would be the reflex for a password, but this
    is a username checked against a deployment constant, not a secret: the
    answer is not a credential and the timing signal is which of two
    configured names it is, which the caller already knows.
    """
    return bool(ADMIN_USER) and user == ADMIN_USER

# ---------------------------------------------------------------------------
# Global DB client references (lazily populated)
# ---------------------------------------------------------------------------
_qdrant: Optional[AsyncQdrantClient] = None
_neo4j_driver = None
_db_initialized = False
_db_lock = asyncio.Lock()

# Global event queue for database changes
db_subscribers: List[asyncio.Queue] = []

async def publish_db_event(user_id: str, event_type: str, payload: Optional[dict] = None):
    """Publishes a database change event to the global queue."""
    event = {
        "user_id": user_id,
        "event_type": event_type,
        "payload": payload or {},
        "timestamp": datetime.now().isoformat()
    }
    for queue in db_subscribers:
        await queue.put(event)

async def get_qdrant() -> AsyncQdrantClient:
    global _qdrant, _db_initialized
    async with _db_lock:
        if _qdrant is None:
                    _qdrant = AsyncQdrantClient(url=QDRANT_URL, check_compatibility=False)
        
        if not _db_initialized:
            if wait_for_service(QDRANT_URL, "Qdrant"):
                try:
                    cols = await _qdrant.get_collections()
                    existing = [c.name for c in cols.collections]
                    if COLLECTION_NAME not in existing:
                        await _qdrant.create_collection(
                            collection_name=COLLECTION_NAME,
                            vectors_config=VectorParams(size=768, distance=Distance.COSINE),
                        )
                    if DIARY_COLLECTION not in existing:
                        await _qdrant.create_collection(
                            collection_name=DIARY_COLLECTION,
                            vectors_config=VectorParams(size=768, distance=Distance.COSINE),
                        )
                    _db_initialized = True
                except Exception as e:
                    logger.error(f"Qdrant init error: {e}")
    return _qdrant

def get_neo4j():
    global _neo4j_driver
    if _neo4j_driver is None:
        if wait_for_service(NEO4J_URL, "Neo4j"):
            try:
                _neo4j_driver = GraphDatabase.driver(NEO4J_URL, auth=(NEO4J_USER, NEO4J_PASS))
                with _neo4j_driver.session() as s:
                    s.run("CREATE INDEX fact_user_id_index IF NOT EXISTS FOR (f:Fact) ON (f.userId)")
                    s.run("CREATE INDEX fact_category_index IF NOT EXISTS FOR (f:Fact) ON (f.category)")
                    s.run("CREATE INDEX diary_date_index IF NOT EXISTS FOR (d:DiaryEntry) ON (d.date)")
                    # Live notes: the segment list is always filtered by both
                    # the transcription and the user, and a note deletion
                    # finds segments by what consumed them.
                    s.run("CREATE INDEX transcription_user_id_index IF NOT EXISTS FOR (t:Transcription) ON (t.userId)")
                    s.run("CREATE INDEX segment_transcription_user_index IF NOT EXISTS FOR (s:TranscriptionSegment) ON (s.transcriptionId, s.userId)")
                    s.run("CREATE INDEX segment_consumed_by_index IF NOT EXISTS FOR (s:TranscriptionSegment) ON (s.consumedBy)")
                    # ASR mishear corrections are always looked up by the user
                    # and the client they belong to.
                    s.run("CREATE INDEX term_correction_user_client_index IF NOT EXISTS FOR (c:TermCorrection) ON (c.userId, c.clientId)")
                    s.run("OPTIONAL MATCH (a)-[:MENTIONS]->(b) RETURN 1 LIMIT 0")
            except Exception as e:
                logger.error(f"Neo4j init error: {e}")
                if _neo4j_driver is not None:
                    _neo4j_driver.close()
                _neo4j_driver = None
    return _neo4j_driver

# ---------------------------------------------------------------------------
# Service readiness
# ---------------------------------------------------------------------------
def _parse_url(url: str):
    clean = url.replace("http://", "").replace("bolt://", "").split("/")[0]
    if ":" in clean:
        host, port = clean.split(":", 1)
        return host, int(port)
    return clean, 80

def wait_for_service(url: str, label: str, max_retries: int = 5) -> bool:
    host, port = _parse_url(url)
    for _ in range(max_retries):
        try:
            with socket.create_connection((host, port), timeout=2):
                logger.info(f"{label} is ready at {host}:{port}")
                return True
        except Exception:
            time.sleep(2)
    logger.warning(f"{label} not reachable after {max_retries} retries")
    return False


def _ollama_model_matches(installed, wanted: str) -> bool:
    """Is ``wanted`` already present in Ollama's reported model names?

    Ollama reports a tagless model as ``name:latest`` and an untagged one as
    ``name:any``, while the configuration usually just says ``name``. A plain
    set membership test therefore never matches and the model is re-pulled on
    every boot -- 23 unnecessary downloads of a 274MB embedder in one week.
    """
    wanted = (wanted or "").strip()
    if not wanted:
        return False
    if wanted in installed:
        return True
    # A configured name that already carries a tag must match exactly, or via
    # the implicit :latest. Only a tagless name may also satisfy :any.
    base, sep, tag = wanted.rpartition(":")
    if not sep:
        base, tag = wanted, ""
    for name in installed:
        name_base, _, name_tag = name.rpartition(":")
        if not _:
            continue
        if name_base != base:
            continue
        if not tag or name_tag in (tag, "latest") or (not tag and name_tag == "any"):
            return True
    return False


def _model_url_pairs() -> list[tuple[str, str]]:
    """(model, base_url) pairs for every configured role."""
    pairs = [
        (EMBED_MODEL, OLLAMA_URL),
        (TINY_MODEL, TINY_LLM_URL),
        (SMALL_MODEL, SMALL_LLM_URL),
        (LARGE_MODEL, LARGE_LLM_URL),
    ]
    seen = set()
    out = []
    for model, url in pairs:
        model = (model or "").strip()
        url = (url or OLLAMA_URL).rstrip("/")
        if not model:
            continue
        key = (model, url)
        if key in seen:
            continue
        seen.add(key)
        out.append(key)
    return out


def _provider_for_url(url: str) -> str:
    u = (url or "").rstrip("/")
    for prov, cfg in ((TINY_PROVIDER, TINY_LLM_URL), (SMALL_PROVIDER, SMALL_LLM_URL), (LARGE_PROVIDER, LARGE_LLM_URL)):
        if u == (cfg or "").rstrip("/"):
            return (prov or "ollama").strip().lower()
    return "ollama"


async def ensure_ollama_models() -> None:
    """Ensure every configured model is available on its endpoint before startup."""
    by_url: dict[str, list[str]] = {}
    for model, url in _model_url_pairs():
        by_url.setdefault(url, []).append(model)

    for url, models in by_url.items():
        if _provider_for_url(url) != "ollama":
            logger.warning(f"Skipping Ollama model ensure for non-ollama provider at {url}: {models}")
            continue
        if not wait_for_service(url, f"Ollama ({url})"):
            raise RuntimeError(f"LLM endpoint is not reachable at {url}")

        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
            logger.warning(f"Ollama request: GET {url}/api/tags")
            response = await client.get(f"{url}/api/tags")
            logger.warning(
                f"Ollama response: GET /api/tags status={response.status_code} body={response.text}"
            )
            response.raise_for_status()
            installed = {
                model.get("name")
                for model in response.json().get("models", [])
                if model.get("name")
            }

            for model in models:
                if _ollama_model_matches(installed, model):
                    logger.warning(f"Ollama result: model ready: {model} @ {url}")
                    continue

                logger.warning(f"Ollama model missing; downloading: {model} @ {url}")
                pull_request = {"name": model, "stream": True}
                logger.warning(f"Ollama request: POST {url}/api/pull body={pull_request}")
                async with client.stream(
                    "POST",
                    f"{url}/api/pull",
                    json=pull_request,
                ) as pull_response:
                    pull_response.raise_for_status()
                    last_status = ""
                    async for line in pull_response.aiter_lines():
                        if not line:
                            continue
                        update = json.loads(line)
                        status = update.get("status", "")
                        if status and status != last_status:
                            logger.warning(f"Ollama response: POST /api/pull model={model} update={update}")
                            last_status = status
                        if update.get("error"):
                            raise RuntimeError(f"Ollama failed to pull {model}: {update['error']}")

                logger.warning(f"Ollama result: model download complete: {model} @ {url}")


# ---------------------------------------------------------------------------
# Server status
#
# A snapshot of Ollama's residency, for the status widget in the corner of the
# Memories/Diary pages and the model panel on the Setup page. It is polled on a
# slow interval and pushed over SSE only when the fingerprint changes, so this
# is deliberately not on the request path and carries its own short timeout: a
# status probe must never be the reason a search is slow. The pure half of the
# snapshot lives in status_monitor.py so it can be tested without httpx.
# ---------------------------------------------------------------------------
STATUS_POLL_SECONDS = max(2.0, float(os.getenv("MEM_STATUS_POLL_SECONDS", "10")))
# Long enough for Ollama to answer on a loaded GPU, short enough that a wedged
# service shows up as "down" rather than as a widget frozen on the last answer.
STATUS_HTTP_TIMEOUT = max(1.0, float(os.getenv("MEM_STATUS_HTTP_TIMEOUT", "8")))
# Whether this host is supposed to run models on a GPU. When it is, a resident
# model with no VRAM is a failure worth naming in the widget: the CUDA/Vulkan
# driver died, llama-server silently fell back to the CPU, and every latency
# figure is meaningless while the service still answers every request. On a
# CPU-only deployment the same snapshot is correct, so the note is suppressed.
GPU_EXPECTED = str(os.getenv("MEM_GPU_EXPECTED") or "1").strip().lower() in ("1", "true", "yes", "on")


def configured_model_roles() -> list:
    """The role -> model map the status widget labels models with."""
    return status_monitor.model_roles(
        embedder=EMBED_MODEL,
        tiny=TINY_MODEL,
        small=SMALL_MODEL,
        large=LARGE_MODEL,
    )


async def _fetch_ollama_status_one(url: str) -> tuple[dict | None, dict | None, dict | None, list[str]]:
    warnings: list[str] = []
    version = tags = ps = None
    async with httpx.AsyncClient(timeout=STATUS_HTTP_TIMEOUT) as client:
        bodies = {}
        for label, endpoint in (("version", "/api/version"),
                                ("ps", "/api/ps"),
                                ("tags", "/api/tags")):
            response = await client.get(f"{url}{endpoint}")
            if response.status_code != 200:
                warnings.append(f"{endpoint} returned HTTP {response.status_code}: "
                                f"{_ollama_detail(response)}")
                continue
            try:
                bodies[label] = response.json()
            except Exception:
                warnings.append(f"{endpoint} returned a body that is not JSON")
        version, ps, tags = bodies.get("version"), bodies.get("ps"), bodies.get("tags")
    return version, tags, ps, warnings


async def fetch_ollama_status() -> dict:
    """One status snapshot. Never raises: a dead service is a snapshot, not an exception."""
    roles = configured_model_roles()
    warnings: list[str] = []
    urls = [OLLAMA_URL]
    if LARGE_LLM_URL.rstrip("/") != OLLAMA_URL.rstrip("/"):
        urls.append(LARGE_LLM_URL.rstrip("/"))
    urls = [u for u in urls if _provider_for_url(u) == "ollama"]

    version = None
    merged_tags: list[dict] = []
    merged_ps: list[dict] = []
    seen_tag = set()
    seen_ps = set()
    errors = []
    for url in urls:
        try:
            v, tags, ps, w = await _fetch_ollama_status_one(url)
            warnings.extend(w)
            if version is None and v is not None:
                version = v
            for item in ((tags or {}).get("models") or []):
                name = str((item or {}).get("name") or (item or {}).get("model") or "")
                if name and name in seen_tag:
                    continue
                if name:
                    seen_tag.add(name)
                merged_tags.append(item)
            for item in ((ps or {}).get("models") or []):
                name = str((item or {}).get("name") or (item or {}).get("model") or "")
                if name and name in seen_ps:
                    continue
                if name:
                    seen_ps.add(name)
                merged_ps.append(item)
        except Exception as exc:
            errors.append(f"{url}: {type(exc).__name__}: {exc}")

    if errors and not merged_tags and version is None:
        return status_monitor.build_status(
            roles=roles, url=OLLAMA_URL, maintenance=active_maintenance(),
            error="; ".join(errors),
            gpu_expected=GPU_EXPECTED,
        )
    # Show configured non-Ollama providers (e.g. Strata/OpenAI) in status.
    for model, url in _model_url_pairs():
        if _provider_for_url(url) != "ollama" and model and model not in seen_tag:
            seen_tag.add(model)
            merged_tags.append({"name": model, "model": model, "details": {"provider": _provider_for_url(url), "remote": True}})
    warnings.extend(errors)
    return status_monitor.build_status(
        roles=roles, url=OLLAMA_URL, version=version,
        tags={"models": merged_tags}, ps={"models": merged_ps},
        warnings=warnings, maintenance=active_maintenance(),
        gpu_expected=GPU_EXPECTED,
    )


async def unload_ollama_model(model: str, base_url: str = "") -> None:
    """Evict a resident model from VRAM/RAM.

    ``keep_alive: 0`` is Ollama's documented unload, and it is the only
    supported way to do this: there is no DELETE. A model that is not resident
    answers 200 and does nothing, which is why the caller validates the name
    against the live snapshot first — a typo here would otherwise be a silent
    no-op behind a 200.
    """
    resolved_url = (base_url or OLLAMA_URL).rstrip("/")
    body = {"model": model, "keep_alive": 0}
    logger.warning(f"Ollama request: POST {resolved_url}/api/generate body={body}")
    async with httpx.AsyncClient(timeout=STATUS_HTTP_TIMEOUT) as client:
        try:
            response = await client.post(f"{resolved_url}/api/generate", json=body)
        except Exception as exc:
            raise RuntimeError(
                f"Could not reach Ollama at {resolved_url} to unload {model}: "
                f"{type(exc).__name__}: {exc}"
            ) from exc
        if response.status_code != 200:
            detail = _ollama_detail(response)
            logger.warning(
                f"Ollama response: POST /api/generate unload status={response.status_code} body={response.text}"
            )
            raise RuntimeError(
                f"Ollama refused to unload {model} (HTTP {response.status_code}): {detail}"
            )
    logger.warning(f"Ollama result: model unloaded: {model}")


def clean_extracted_people_names(names: list) -> list[str]:
    """Normalize extracted names and remove speaker placeholder labels."""
    cleaned = []
    seen = set()
    for raw_name in names:
        name = re.sub(r"\s+", " ", str(raw_name)).strip()
        if not name or re.fullmatch(r"SPEAKER\s*#?\s*\d+", name, re.IGNORECASE):
            continue
        key = name.casefold()
        if key not in seen:
            seen.add(key)
            cleaned.append(name)
    return cleaned

# ---------------------------------------------------------------------------
# Embedding
# ---------------------------------------------------------------------------
_EMBEDDING_CACHE: dict = {}
EMBED_CACHE_MAX = 2048
EMBED_RETRIES = max(0, int(os.getenv("MEM_EMBED_RETRIES", "2")))
EMBED_RETRY_BACKOFF = float(os.getenv("MEM_EMBED_RETRY_BACKOFF", "1.5"))
# Character budget for one embedding. Ollama serves embedding models with a
# smaller window than the model advertises (num_ctx defaults to 2048-4096
# regardless of the model's real 8192), so a long fact or diary entry can blow
# the limit while looking modest on screen. Measured against the production
# embedder: 11189 chars was refused as too long, 6000 accepted — a window of
# about 2048 tokens, so ~2000 tokens of English is what actually fits. 8000
# chars clears it with headroom. The old 12000 default assumed the upper end of
# that 2048-4096 range and was over budget for this model, which the shrink
# ladder absorbed, so nothing broke — but every long record paid a rejected
# request before succeeding. Raise it if your model genuinely has room, lower it
# if you see 500s in the log.
EMBED_MAX_CHARS = max(500, int(os.getenv("MEM_EMBED_MAX_CHARS", "8000")))
# Statuses worth a second attempt. A 5xx from Ollama is usually a cold model
# load or two requests racing to load the same model, both of which clear.
# 4xx is not retried: a bad model name or a missing route will not fix itself.
_EMBED_RETRY_STATUS = frozenset({408, 409, 429, 500, 502, 503, 504})
# Deterministic failures dressed as a 500. The same bytes will fail the same way
# forever, so these are never retried on the same input — the remedy is a
# smaller input, not another attempt.
_EMBED_INPUT_ERRORS = (
    "exceeds the context length",
    "context length",
    "input is too long",
    "maximum context",
)


def _ollama_detail(resp) -> str:
    """Pull the reason out of an Ollama error body.

    Ollama answers 500 with {"error": "..."} and that string is the only thing
    that distinguishes "model not pulled" from "out of memory" from "route
    removed". Without it the traceback shows a status code and nothing else.
    """
    text = (getattr(resp, "text", "") or "").strip()
    if not text:
        return "(empty response body)"
    try:
        payload = resp.json()
    except ValueError:
        return text[:500]
    if isinstance(payload, dict) and payload.get("error"):
        return str(payload["error"])[:500]
    return text[:500]


async def _embed_once(client, endpoint: str, body: dict) -> tuple:
    """One embed call. Returns (vector, retryable, detail)."""
    resp = await client.post(f"{OLLAMA_URL}{endpoint}", json=body)
    if resp.is_error:
        return None, resp.status_code in _EMBED_RETRY_STATUS, f"HTTP {resp.status_code}: {_ollama_detail(resp)}"
    try:
        payload = resp.json()
    except ValueError:
        return None, False, f"non-JSON response: {(resp.text or '')[:200]}"
    # /api/embed answers {"embeddings": [[...]]}; /api/embeddings answers
    # {"embedding": [...]}. Accept either so a server-side switch is invisible.
    vectors = payload.get("embeddings")
    if isinstance(vectors, list) and vectors and isinstance(vectors[0], list):
        return vectors[0], False, ""
    single = payload.get("embedding")
    if isinstance(single, list) and single:
        return single, False, ""
    return None, False, f"no embedding in response (keys: {sorted(payload)[:6]})"


def _is_input_too_long(detail: str) -> bool:
    """True when Ollama rejected the text itself, not the request."""
    lowered = (detail or "").lower()
    return any(hint in lowered for hint in _EMBED_INPUT_ERRORS)


def _truncate_for_embed(text: str) -> str:
    """Cut to the char budget, keeping the head and tail.

    Head-only truncation is the usual choice, but a long transcription puts the
    subject at the top and the conclusions at the bottom, and the tail is what a
    search query is most likely to match. Both ends are kept.
    """
    if len(text) <= EMBED_MAX_CHARS:
        return text
    # The separator is part of the budget, not an extra on top of it: the point
    # of a ceiling is that the result is guaranteed to fit.
    marker = "\n...\n"
    room = EMBED_MAX_CHARS - len(marker)
    head = int(room * 0.75)
    return f"{text[:head]}{marker}{text[-(room - head):]}"


async def get_embedding(text: str) -> List[float]:
    """Embed text via Ollama, memoizing results for the process lifetime.

    Embeddings are deterministic per (model, text), and a single search fans out
    to one Ollama round trip per query variant. The cache collapses repeats across
    variants, repeats within a request, and repeat searches by the agent.

    The legacy /api/embeddings route is tried first and /api/embed second: the
    Ollama image is unpinned, and the older route is the one that goes away. A
    failure that is plausibly transient is retried before it is surfaced.

    Text longer than ``EMBED_MAX_CHARS`` is truncated to fit the embedder's
    context window, and if Ollama still reports the input as too long the text
    is halved and tried again. Ollama answers that case with a 500, so without
    this an oversized fact would be re-sent five times and then fail outright.

    Logging policy, since embedding is the high-volume path (one call per query
    variant per search, plus one per write) and production runs at
    LOG_LEVEL=WARNING:

      * per-attempt failures and retries — DEBUG. A degraded Ollama must not emit
        a WARNING per call and bury the chat traffic that level exists for.
      * input too long — WARNING. This is rare and it means the stored vector is
        a lossy summary, which the operator needs to know about.
      * embedding failed — ERROR, once, carrying Ollama's own error body and the
        ``ollama pull`` fix. This is the only failure signal for this path.
    """
    key = (EMBED_MODEL, text)
    cached = _EMBEDDING_CACHE.get(key)
    if cached is not None:
        return cached

    if len(text) > EMBED_MAX_CHARS:
        logger.warning(
            f"Embedding {EMBED_MODEL}: input is {len(text)} chars, over the "
            f"{EMBED_MAX_CHARS} budget — truncating (head and tail kept)"
        )
    work = _truncate_for_embed(text)

    endpoints = (
        ("/api/embeddings", {"model": EMBED_MODEL, "prompt": None}),
        ("/api/embed", {"model": EMBED_MODEL, "input": None}),
    )
    last_detail = ""
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
        for endpoint, body in endpoints:
            field = "prompt" if "prompt" in body else "input"
            attempt = 0
            while True:
                body[field] = work
                if attempt:
                    delay = EMBED_RETRY_BACKOFF * attempt
                    logger.debug(
                        f"Ollama embed retry {attempt}/{EMBED_RETRIES} on {endpoint} "
                        f"in {delay:.1f}s — {last_detail}"
                    )
                    await asyncio.sleep(delay)
                try:
                    vector, retryable, detail = await _embed_once(client, endpoint, body)
                except httpx.HTTPError as exc:
                    last_detail = f"{type(exc).__name__}: {exc}"
                    logger.debug(f"Ollama embed transport error on {endpoint}: {last_detail}")
                    attempt += 1
                    if attempt > EMBED_RETRIES:
                        break
                    continue
                if vector is not None:
                    logger.debug(f"Ollama result: embedding model={EMBED_MODEL} dimensions={len(vector)}")
                    if len(_EMBEDDING_CACHE) >= EMBED_CACHE_MAX:
                        _EMBEDDING_CACHE.pop(next(iter(_EMBEDDING_CACHE)))
                    _EMBEDDING_CACHE[key] = vector
                    return vector
                last_detail = detail
                if _is_input_too_long(detail):
                    # Deterministic. Re-sending the same bytes cannot help, and
                    # the budget is only an estimate of the real window — halve
                    # and retry immediately, without spending a backoff.
                    shrunk = work[:len(work) // 2]
                    if len(shrunk) < 200 or shrunk == work:
                        break  # already tiny; something else is wrong
                    logger.warning(
                        f"Ollama embed input too long on {endpoint} "
                        f"({len(work)} chars) — retrying with {len(shrunk)}"
                    )
                    work = shrunk
                    continue
                logger.debug(
                    f"Ollama embed failed on {endpoint} model={EMBED_MODEL} — {detail}"
                )
                if not retryable:
                    break  # this route will not do better; try the other one
                attempt += 1
                if attempt > EMBED_RETRIES:
                    break

    # The one place a failed embed is reported. Every attempt above is DEBUG so a
    # degraded Ollama cannot flood the log; the reason is carried forward and
    # surfaced once, here, with the fix.
    reason = last_detail or "no detail from Ollama"
    logger.error(
        f"Ollama embed failed for model {EMBED_MODEL!r} on both routes: {reason}. "
        f"If the model is missing, run: docker exec ollama ollama pull {EMBED_MODEL}"
    )
    raise RuntimeError(
        f"Embedding failed for model {EMBED_MODEL!r}: {reason}. "
        f"Confirm the Ollama container is healthy and the model is present "
        f"(docker exec ollama ollama pull {EMBED_MODEL})."
    )


def _llm_excerpt(text: str, limit: int = 0) -> str:
    """Shorten text for a single log line, and flatten it to stay one line.

    Prompts and model answers are both multi-line by nature, and a raw newline in
    a RotatingFileHandler record makes one logical event span several lines — at
    which point `grep` reports a truncated fragment as if it were the whole
    message, and the line-oriented tooling reads timestamps that are not there.
    So the excerpt escapes the whitespace it contains rather than emitting it.

    The elision marker carries the *total* length, because the whole reason for
    looking at this is a call that behaved unexpectedly and the first question
    is always "how much was there that I cannot see".
    """
    budget = limit or LLM_LOG_CHARS
    body = text if isinstance(text, str) else str(text)
    if budget <= 0:
        # Content logging turned off. Not "unlimited" -- an operator disabling
        # this wants the sizes back, not every prompt written to disk forever.
        return ""
    if len(body) <= budget:
        excerpt = body
    else:
        excerpt = body[:budget] + f"…+{len(body) - budget} more chars"
    return (excerpt.replace("\\", "\\\\")
                  .replace("\r\n", "\\n")
                  .replace("\n", "\\n")
                  .replace("\r", "\\r")
                  .replace("\t", "\\t"))


def _ollama_timing(body) -> str:
    """Summarise an /api/chat body's timings in the units a human reads.

    Ollama answers 200 with `content:""` when the model emits a stop token as its
    first token, and the numbers in that body are the whole diagnosis. Production
    reported exactly that after **85 s** of prompt evaluation over 2449 tokens
    (~29 tok/s) with every other model unloaded -- a prompt rate in the tens of
    tokens per second means CPU inference, which is the opposite of "the model
    ran out of memory next to the transcriber" and sends the reader to the wrong
    place. Without this the log line said only "the model answered with nothing".
    """
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        return ""
    if not isinstance(data, dict):
        return ""

    def _seconds(key):
        try:
            return float(data.get(key) or 0) / 1e9
        except (TypeError, ValueError):
            return 0.0

    def _count(key):
        try:
            return int(data.get(key) or 0)
        except (TypeError, ValueError):
            return 0

    prompt_tokens = _count("prompt_eval_count")
    prompt_seconds = _seconds("prompt_eval_duration")
    parts = []
    if prompt_tokens and prompt_seconds > 0:
        rate = prompt_tokens / prompt_seconds
        parts.append(
            f"prompt={prompt_tokens} tok in {prompt_seconds:.1f}s ({rate:.0f} tok/s)"
        )
        if rate < 100:
            parts.append(
                "CPU-speed prompt evaluation -- `docker exec ollama ollama ps` "
                "must say 100% GPU, and a bare `docker compose up -d ollama` "
                "drops the GPU overlay"
            )
    parts.append(f"answer={_count('eval_count')} tok")
    load_seconds = _seconds("load_duration")
    if load_seconds:
        parts.append(f"load={load_seconds:.1f}s")
    reason = data.get("done_reason")
    if reason:
        parts.append(f"done_reason={reason}")
    return ", ".join(parts)


def _ollama_failure_hint(body) -> str:
    """A remedy for an Ollama error, when the body names a known one.

    A GPU that is over-committed does not fail politely. Production lost the
    Vulkan device mid-decode (`ggml_vulkan: device lost on Vulkan0`), Ollama fell
    back to its CPU runner, that runner hit a llama.cpp assertion and the process
    dumped core -- so the 500 that reached us was really "the card ran out", and
    the retry that follows fails too because the runner is gone. The body carries
    the words; only this function knows what they mean.
    """
    text = str(body or "").lower()
    if not text:
        return ""
    if "device lost" in text or "devicelost" in text or "llama-server terminated" in text:
        return (
            "Ollama lost the GPU and its runner died with it, so every call "
            "fails until it respawns: `docker compose restart ollama`. Then "
            "check `docker exec ollama ollama ps` -- the card is 4 GB shared "
            "with ASR, and OLLAMA_MAX_LOADED_MODELS (2) / OLLAMA_NUM_PARALLEL (1) "
            "in docker-compose.yml are what keep it from over-committing"
        )
    return ""


async def _model_sampling_defaults(base_url: str, model: str) -> dict:
    """The model's own recommended sampling settings, if the server exposes them.

    Ollama reads author-recommended sampling from GGUF `general.sampling.*`
    metadata when a request omits those fields, and /api/show returns the same
    metadata under `model_info`. Sending the recommended values keeps the app
    from overriding them with a contradictory preset (the QAT small model asks
    for temperature 1.0, top_p 0.95 and top_k 64). A model whose card gives no
    recommendation (granite3.3:2b) returns {}, and the caller keeps its greedy
    default -- an app decision, not a vendor claim.
    """
    cache = getattr(_model_sampling_defaults, "_cache", None)
    if cache is None:
        cache = _model_sampling_defaults._cache = {}
    key = (base_url, model)
    if key in cache:
        return dict(cache[key])
    found: dict = {}
    try:
        async with httpx.AsyncClient(
                timeout=httpx.Timeout(5.0, connect=LLM_CONNECT_TIMEOUT)) as client:
            resp = await client.post(f"{base_url}/api/show", json={"model": model})
        if not resp.is_error:
            info = (resp.json() or {}).get("model_info") or {}
            for meta_key, option, cast in (
                ("general.sampling.temp", "temperature", float),
                ("general.sampling.top_p", "top_p", float),
                ("general.sampling.top_k", "top_k", int),
                ("general.sampling.penalty_repeat", "repeat_penalty", float),
                ("general.sampling.penalty_last_n", "repeat_last_n", int),
            ):
                value = info.get(meta_key)
                if value is not None:
                    try:
                        found[option] = cast(value)
                    except (TypeError, ValueError):
                        pass
    except Exception:
        found = {}
    cache[key] = found
    return dict(found)


async def get_llm_response(prompt: str, system: str = "", model: str = "",
                           num_predict: int = 0, timeout: float = 0.0,
                           options: Optional[dict] = None,
                           tools: Optional[list] = None,
                           history: Optional[list] = None,
                           return_message: bool = False,
                           label: str = "",
                           format: Optional[dict] = None,
                           base_url: str = "",
                           provider: str = "",
                           api_key: str = "",
                           conversation_id: str = "",
                           closed_label: bool = False,
                           speed: bool = False,
                           exact: bool = False,
                           irreversible: bool = False,
                           task: str = ""):
    """Call Ollama /api/chat and return the assistant's text response.

    Uses SMALL_MODEL by default unless overridden by `model`, and applies the
    local LLM server directives: short closed-label calls route to tiny,
    tool/multi-turn/long/exact/irreversible calls route to large, and a model
    whose card has no sampling uses its directive sampling fallback. `base_url`
    selects the Ollama-compatible endpoint (defaults to OLLAMA_URL / MEM_LLM_URL).
    Read timeout is LLM_TIMEOUT (MEM_LLM_TIMEOUT, default 300 s); pass `timeout`
    to shorten it for a call that sits in front of a user waiting on it.
    Strips <think>…</think> blocks produced by reasoning models (e.g. Qwen3).
    Pass num_predict > 0 to cap/guarantee the output token budget.
    Pass `label` on the extraction calls to have the response's Ollama timings
    (prompt_eval_count and friends) logged at INFO under that label — the
    prompt-cache receipt that says whether the KV prefix was reused.

    Every failure mode is logged with the model, the prompt size and the elapsed
    time, and the ones that mean "no answer is possible" raise RuntimeError
    naming the remedy. A bare httpx exception propagating out of here is what
    made a slow host look like a dead service: the WARNING request line was
    written, the response line never was, and nothing in between explained the
    gap. An *empty* answer is logged but still returned, because callers have
    deliberate fallbacks for it.
    """
    if history is not None:
        # The caller already holds the conversation -- the live note's tool loop
        # is the only caller that does -- and rebuilding it here would drop the
        # assistant turns that carry the tool calls, which is exactly the part
        # the model needs to see its own request answered.
        messages: list = list(history)
    else:
        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
    # Estimate the conversation actually sent. Counting both the prompt and a
    # history that already contains it double-counts the whole prompt and can
    # force the large model on a mid-sized conversation.
    planned_tier = plan_llm_tier(
        "", history=messages, tools=tools,
        closed_label=closed_label, speed=speed, exact=exact,
        irreversible=irreversible, task=task,
    )
    if model:
        resolved_model = model
        resolved_url = (base_url or OLLAMA_URL).rstrip("/")
        resolved_provider = (provider or "ollama").strip().lower()
        resolved_key = api_key or ""
        # Hard directives win over a lower-tier explicit model, but never over
        # a custom/unknown model id (benchmarks and tests pass those).
        if planned_tier == "large" and resolved_model in (TINY_MODEL, SMALL_MODEL):
            _m, _u, _p, _k = _llm_tier_route("large")
            if _m and _m != resolved_model:
                resolved_model = _m
                if not base_url or base_url.rstrip("/") in {
                    TINY_LLM_URL.rstrip("/"), SMALL_LLM_URL.rstrip("/"),
                }:
                    resolved_url = (_u or OLLAMA_URL).rstrip("/")
                if not provider:
                    resolved_provider = (_p or "ollama").strip().lower()
                    resolved_key = resolved_key or _k
    else:
        _m, _u, _p, _k = _llm_tier_route(planned_tier)
        resolved_model = _m or SMALL_MODEL
        resolved_url = (base_url or _u or OLLAMA_URL).rstrip("/")
        resolved_provider = (provider or _p or "ollama").strip().lower()
        resolved_key = api_key or _k or ""
    if not provider:
        for _prov, _url, _key in ((TINY_PROVIDER, TINY_LLM_URL, TINY_API_KEY),
                                  (SMALL_PROVIDER, SMALL_LLM_URL, SMALL_API_KEY),
                                  (LARGE_PROVIDER, LARGE_LLM_URL, LARGE_API_KEY)):
            if _prov != "ollama" and resolved_url == (_url or "").rstrip("/"):
                resolved_provider = _prov
                resolved_key = resolved_key or _key
                break
    body_options: dict = {}
    if resolved_provider != "openai":
        # Inherit the model's recommended sampling (GGUF general.sampling.* via
        # Ollama) instead of overriding it with a client-side preset. Models
        # that recommend nothing keep the app's greedy default.
        body_options = await _model_sampling_defaults(resolved_url, resolved_model)
        if not body_options:
            body_options = _llm_directive_sampling(resolved_model)
        if not body_options:
            body_options = {"temperature": 0.0}
    if options:
        # Caller-supplied keys win, including temperature: a caller that names a
        # sampling setting has a reason to, and silently keeping the model
        # default would make the retry below a retry of the same decode.
        body_options.update({k: v for k, v in options.items() if v is not None})
    if num_predict > 0:
        body_options["num_predict"] = num_predict
    request_body = {
        "model": resolved_model,
        "messages": messages,
        "stream": False,
        "think": False,
        "options": body_options,
    }
    if LLM_KEEP_ALIVE:
        request_body["keep_alive"] = LLM_KEEP_ALIVE
    if tools:
        # Ollama's /api/chat takes OpenAI-shaped function schemas. Whether a
        # given model *uses* them is the model's business; sending them is what
        # makes the capability possible at all, and the loop that answers a call
        # lives in the caller that supplied the executors.
        request_body["tools"] = list(tools)
    if format is not None:
        # Ollama's native JSON-schema mode: the grammar makes structural
        # drift (fences, key-keyed objects, a comma string where an array
        # belongs) unrepresentable. It constrains type, not membership — a
        # hallucinated client name is still a perfectly valid string — so
        # callers keep their name resolution and guards.
        request_body["format"] = format
    budget = timeout or LLM_TIMEOUT
    url = f"{resolved_url}/api/chat"
    # Routine chat traffic at INFO, not WARNING: every call logged a
    # request/response/result triple at WARNING, which at production
    # LOG_LEVEL=WARNING filled memory-vault.log with prompt excerpts and
    # buried real warnings. Failures below still log at ERROR.
    logger.info(
        f"Ollama request: POST {resolved_url}/api/chat model={resolved_model} "
        f"prompt_chars={len(prompt)} system_chars={len(system)} timeout_s={budget:g} "
        f"system={_llm_excerpt(system)} prompt={_llm_excerpt(prompt)}"
    )
    started = time.monotonic()
    used_format_fallback = False

    def _stats(outcome, **extra):
        # One line per call on every terminal path, through the dedicated
        # LOG_LEVEL-independent logger. At production WARNING the request and
        # response lines above are dropped; this is what still records how much
        # traffic there was and how each call ended.
        fields = {
            "kind": "chat",
            "model": resolved_model,
            "label": label or "-",
            "outcome": outcome,
            "prompt_chars": len(prompt),
            "system_chars": len(system),
            "elapsed_s": round(time.monotonic() - started, 1),
        }
        if conversation_id:
            # The harness generates one id per conversation; on the one stats
            # line per call it is what lets an LLM call and its tool rounds be
            # grepped together. Absent (not empty) when no caller passed one,
            # so the line for every existing call site is unchanged.
            fields["conversation_id"] = conversation_id
        if used_format_fallback:
            fields["format_fallback"] = True
        fields.update(extra)
        log_llm_stats(**fields)

    if resolved_provider == "openai":
        # Sampling is the server's unless the caller or an explicit knob names
        # it: an omitted temperature/top_p lets llama.cpp apply the model's
        # default_generation_settings (the recommended settings for Strata's
        # model are temperature 1.0, top_p 0.95, top_k 20). Sending 0.0 here
        # used to override them silently.
        caller = options or {}
        temp = caller.get("temperature")
        if temp is None:
            temp = LARGE_TEMPERATURE
        openai_body = {
            "model": resolved_model,
            "messages": messages,
            "stream": False,
        }
        if temp is not None:
            openai_body["temperature"] = temp
        top_p = caller.get("top_p")
        if top_p is None:
            top_p = LARGE_TOP_P
        if top_p is not None:
            openai_body["top_p"] = top_p
        top_k = caller.get("top_k")
        if top_k is not None:
            openai_body["top_k"] = top_k
        max_tok = num_predict if num_predict > 0 else LARGE_MAX_TOKENS
        if max_tok and max_tok > 0:
            openai_body["max_tokens"] = max_tok
        if LARGE_REASONING_EFFORT:
            # Top-level field the server hands to the chat template as
            # `reasoning_effort`; the template owns what each value means.
            openai_body["reasoning_effort"] = LARGE_REASONING_EFFORT
        if tools:
            openai_body["tools"] = list(tools)
        if format is not None:
            # Best-effort JSON mode for OpenAI-compatible endpoints.
            openai_body["response_format"] = {"type": "json_object"}
        headers = {"Content-Type": "application/json"}
        if resolved_key:
            headers["Authorization"] = f"Bearer {resolved_key}"
        url = resolved_url.rstrip('/') + '/chat/completions'
        logger.info(
            f"OpenAI LLM request: POST {url} model={resolved_model} "
            f"prompt_chars={len(prompt)} system_chars={len(system)} timeout_s={budget:g}")
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(budget, connect=LLM_CONNECT_TIMEOUT)) as client:
                resp = await client.post(url, json=openai_body, headers=headers)
        except httpx.TimeoutException as exc:
            elapsed = time.monotonic() - started
            _stats("timeout", budget_s=budget, error=type(exc).__name__)
            raise RuntimeError(
                f"LLM call to {resolved_model!r} timed out after {elapsed:.1f}s "
                f"(prompt {len(prompt)} chars, budget {budget:g}s)."
            ) from exc
        except httpx.HTTPError as exc:
            _stats("transport_error", budget_s=budget, error=type(exc).__name__)
            raise RuntimeError(f"Could not reach LLM for model {resolved_model!r} at {url}: {exc}") from exc
        if resp.is_error:
            detail = resp.text.strip()
            _stats("http_error", status=resp.status_code)
            raise RuntimeError(
                f"OpenAI-compatible LLM returned HTTP {resp.status_code} for model {resolved_model!r}: {detail[:500]}"
            )
        try:
            payload = resp.json()
            msg = (((payload.get('choices') or [{}])[0]).get('message') or {})
            content = str(msg.get('content') or '')
            tool_calls = msg.get('tool_calls') or []
        except Exception as exc:
            _stats("unreadable_body", status=resp.status_code)
            raise RuntimeError(f"Unreadable OpenAI-compatible response for {resolved_model!r}: {exc}") from exc
        import re as _re
        content = _re.sub(r"<think>.*?</think>", "", content, flags=_re.DOTALL).strip()
        if not content and not tool_calls:
            logger.error(f"LLM returned no content: model={resolved_model}, prompt_chars={len(prompt)}, elapsed_s={time.monotonic()-started:.1f}")
        _stats("empty" if not content and not tool_calls else "success", status=resp.status_code, content_chars=len(content), tool_calls=len(tool_calls))
        if return_message:
            return {"role": "assistant", "content": content, "tool_calls": tool_calls}
        return content

    async def _post_chat(body):
        # One POST with the shipping transport/timeout diagnostics. Both
        # the schema attempt and its no-format fallback go through here
        # so a fallback failure reads exactly like a plain failure.
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(budget, connect=LLM_CONNECT_TIMEOUT)
            ) as client:
                resp = await client.post(url, json=body)
        except httpx.TimeoutException as exc:
            elapsed = time.monotonic() - started
            logger.error(
                f"LLM timeout after {elapsed:.1f}s: model={resolved_model}, "
                f"url={url}, prompt_chars={len(prompt)}, budget_s={budget:g} ({type(exc).__name__}). "
                f"Ollama answered nothing. Raise MEM_LLM_TIMEOUT if the prompt is simply "
                f"long for this host; a prompt this slow usually means the model is running "
                f"on CPU with no GPU available."
            )
            _stats("timeout", budget_s=budget, error=type(exc).__name__)
            raise RuntimeError(
                f"LLM call to {resolved_model!r} timed out after {elapsed:.1f}s "
                f"(prompt {len(prompt)} chars, budget {budget:g}s). Ollama is reachable but "
                f"did not finish generating — raise MEM_LLM_TIMEOUT, or lower "
                f"MEM_SCOPE_TEXT_WINDOW / MEM_PEOPLE_WINDOW if the model is too slow for them."
            ) from exc
        except httpx.HTTPError as exc:
            logger.error(
                f"LLM transport error: model={resolved_model}, url={url}, "
                f"prompt_chars={len(prompt)}: {type(exc).__name__}: {exc}"
            )
            _stats("transport_error", budget_s=budget, error=type(exc).__name__)
            raise RuntimeError(
                f"Could not reach Ollama for model {resolved_model!r} at {url}: {exc}. "
                f"Check the ollama container is healthy and the model is present "
                f"(docker exec ollama ollama pull {resolved_model})."
            ) from exc
        return resp

    resp = await _post_chat(request_body)

    (logger.warning if resp.is_error else logger.info)(
        f"Ollama response: POST /api/chat status={resp.status_code} "
        f"response_chars={len(resp.text)} body={_llm_excerpt(resp.text)}"
    )
    if resp.is_error and format is not None:
        # A schema some model cannot initialise (measured live: Nanbeige's
        # GGUF answers a `format` request with HTTP 400 'Failed to initialize
        # samplers' while the same request without it works) must not turn a
        # working call into a failed one. Retry exactly once without the
        # schema; the caller's defensive parser still handles the answer.
        # Only an HTTP status retries — a timeout or transport error above
        # has already raised, so this cannot double a slow call.
        logger.warning(
            f"LLM format schema rejected: status={resp.status_code}, "
            f"model={resolved_model}, retrying once without format: "
            f"{resp.text.strip()[:200]}"
        )
        fallback_body = {k: v for k, v in request_body.items() if k != "format"}
        used_format_fallback = True
        resp = await _post_chat(fallback_body)
        (logger.warning if resp.is_error else logger.info)(
            f"Ollama response: POST /api/chat status={resp.status_code} "
            f"response_chars={len(resp.text)} body={_llm_excerpt(resp.text)}"
        )
    if resp.is_error:
        detail = resp.text.strip()
        logger.error(
            f"LLM request failed: status={resp.status_code}, model={resolved_model}, "
            f"url={url}, response={detail[:500]}"
        )
        hint = _ollama_failure_hint(detail)
        _stats("http_error", status=resp.status_code)
        raise RuntimeError(
            f"Ollama returned HTTP {resp.status_code} for model {resolved_model!r}: "
            f"{detail[:500]}" + (f". {hint}" if hint else "")
        )
    try:
        payload = resp.json()
        message = payload["message"]
        if not isinstance(message, dict):
            raise TypeError("the chat message was not an object")
        content = str(message.get("content") or "")
        tool_calls = message.get("tool_calls") or []
    except (ValueError, KeyError, TypeError) as exc:
        logger.error(
            f"LLM response was not a chat message: model={resolved_model}, "
            f"status={resp.status_code}, body={resp.text[:200]}"
        )
        _stats("unreadable_body", status=resp.status_code)
        raise RuntimeError(
            f"Ollama returned an unreadable body for model {resolved_model!r} "
            f"(HTTP {resp.status_code}): {exc}"
        ) from exc
    counts = payload if isinstance(payload, dict) else {}
    if label:
        # The prompt-cache receipt for the labelled extraction calls. Ollama
        # reuses the KV cache for the longest common token prefix of
        # consecutive requests to a loaded model, and `prompt_eval_count` is
        # what it actually evaluated — so a count well below the prompt's
        # ~len/3 tokens (the same ratio the merge guard sizes with) is the
        # signature of a cache hit, and a full count says the prefix diverged.
        # INFO, and only on labelled calls: it is a measurement line for the
        # extraction path, not chat traffic. A diagnostic line must never fail
        # the call it diagnoses, hence the guard.
        try:
            timing = _ollama_timing(resp.text)
        except Exception:
            timing = ""
        if timing:
            logger.info(
                f"[{label}] {timing} (prompt_chars={len(prompt)}, "
                f"~{len(prompt) // 3} tok)"
            )
    # Strip any residual <think>…</think> blocks just in case
    import re as _re
    content = _re.sub(r"<think>.*?</think>", "", content, flags=_re.DOTALL).strip()
    if not content and not tool_calls:
        # Logged hard, but still returned as "". A model that loaded and produced
        # nothing used to be completely invisible -- the caller fell back to the
        # raw query or to no keywords and the vault just quietly got worse.
        # Callers have deliberate fallbacks for an empty answer; breaking those
        # would turn a degraded search into a failed request. The timings are
        # what makes this diagnosable: an immediate stop token and a CPU-rate
        # prompt evaluation are different faults.
        timing = _ollama_timing(resp.text)
        logger.error(
            f"LLM returned no content: model={resolved_model}, "
            f"prompt_chars={len(prompt)}, response_chars={len(resp.text)}, "
            f"elapsed_s={time.monotonic() - started:.1f}"
            + (f", {timing}" if timing else "")
            + ". The model answered with nothing."
        )
    _stats(
        "empty" if not content and not tool_calls else "success",
        status=resp.status_code,
        content_chars=len(content),
        tool_calls=len(tool_calls),
        prompt_eval_count=counts.get("prompt_eval_count"),
        eval_count=counts.get("eval_count"),
    )
    logger.info(
        f"Ollama result: chat model={resolved_model} content_chars={len(content)} "
        f"tool_calls={len(tool_calls)} content={_llm_excerpt(content)}"
    )
    if return_message:
        # The tool loop needs the calls, which `content` alone discards. Only
        # the live-note rewrite asks for this; every other caller gets a string
        # and never learns a tool channel exists.
        return {"role": "assistant", "content": content,
                "tool_calls": tool_calls,
                "usage": {
                    "prompt_tokens": counts.get("prompt_eval_count"),
                    "answer_tokens": counts.get("eval_count"),
                }}
    return content

# ---------------------------------------------------------------------------
# Extraction decode guard
# ---------------------------------------------------------------------------
# Extraction calls ask a small model for a short answer out of a long prompt --
# the people extractor is the one that matters, one call per window. The
# sampling baseline is the model's own recommended settings (GGUF
# `general.sampling.*`, applied by Ollama when the request omits them), and
# a model whose card recommends nothing keeps the app's greedy default. That
# default decode can lock into a token loop: on 2026-10-28 `granite3.3:2b`
# answered a named-entity window with
# `" A A A A A A ..."` to `done_reason: "length"`, answered another with `""`
# and `done_reason: "stop"` after a single token, and aborted two more with
# `{"error":"prediction aborted, token repeat limit reached"}` (HTTP 500).
#
# None of that is the model being "unresponsive" -- it answered every time, in
# 15-70 s. What made it *look* dead is that each failure produced an empty
# window, and the extractor swallowed the exception at DEBUG. So the guard here
# is two things: a repeat penalty that breaks the loop at any temperature, and
# one retry with different sampling, which is the only remedy that has a chance
# when the fault is the decoder rather than the input.
EXTRACT_SAMPLING = {
    "repeat_penalty": 1.15,
    "repeat_last_n": 256,
}

EXTRACT_SAMPLING_RETRY = {
    "temperature": 0.35,
    "repeat_penalty": 1.4,
    "repeat_last_n": 64,
    "top_p": 0.9,
}

# A run this long shares one token this often, and no answer to an extraction
# prompt looks like that. Eight is low on purpose: a false positive costs one
# retry, a false negative costs the whole window.
DEGENERATE_RUN_TOKENS = 8
DEGENERATE_REPEAT_SHARE = 0.6


def is_repeat_abort(message) -> bool:
    """True when Ollama aborted a prediction for repeating itself.

    Worth its own predicate because the remedy differs from every other LLM
    failure here: the prompt was read and the model answered, so waiting,
    raising a timeout or resending the same body changes nothing. Only
    different sampling has a chance.
    """
    return "token repeat limit" in str(message or "").lower()


def is_degenerate_answer(text) -> bool:
    """True when an extraction answer carries no information.

    Empty is the obvious case. The one that took a log dive is a sentence-long
    run of a single token (`" A A A A ..."`), which is not empty, is valid text,
    and parses as "no JSON array" -- so every layer above it treated it as "the
    model found no names" rather than "the model degenerated".
    """
    body = " ".join(str(text or "").split())
    if not body:
        return True
    tokens = body.split(" ")
    if len(tokens) < DEGENERATE_RUN_TOKENS:
        return False
    counts = {}
    for token in tokens:
        counts[token] = counts.get(token, 0) + 1
    return max(counts.values()) / len(tokens) >= DEGENERATE_REPEAT_SHARE


async def get_extraction_response(prompt: str, system: str = "", model: str = "",
                                 num_predict: int = 0, label: str = "",
                                 is_good=None, timeout: float = 0.0,
                                 format: Optional[dict] = None,
                                 base_url: str = "") -> str:
    """One extraction call, retried once when the answer is degenerate.

    `is_good` is the caller's own predicate over the raw answer -- the people
    extractor passes "this parses to a JSON array", which is what lets a genuine
    `[]` (no people in this window) pass without a retry while a sentence of
    `A A A` does not.

    Returns the last answer even when both attempts were unusable, rather than
    raising: every caller already has a deliberate "no names here" path, and
    turning a degraded window into a failed diary save would trade a recall loss
    for an outage. What changes is that the failure is now logged at WARNING
    with the label, so it is visible at the production log level instead of
    being a DEBUG line nobody runs with.
    """
    tag = label or "extraction"

    def acceptable(answer) -> bool:
        if is_degenerate_answer(answer):
            return False
        if is_good is None:
            return True
        try:
            return bool(is_good(answer))
        except Exception:
            return False

    answer = ""
    for attempt in (0, 1):
        options = EXTRACT_SAMPLING if attempt == 0 else EXTRACT_SAMPLING_RETRY
        try:
            answer = await get_llm_response(
                prompt, system=system, model=model, num_predict=num_predict,
                timeout=timeout, options=options, label=tag, format=format,
                base_url=base_url,
            )
        except Exception as exc:
            if not is_repeat_abort(exc) or attempt:
                logger.warning(
                    f"[{tag}] extraction call failed: {type(exc).__name__}: {exc}"
                )
                raise
            logger.warning(
                f"[{tag}] model degenerated into a token loop "
                f"({type(exc).__name__}) — retrying with different sampling"
            )
            continue
        if acceptable(answer):
            if attempt:
                logger.warning(f"[{tag}] the retry recovered a usable answer")
            return answer
        if attempt:
            break
        logger.warning(
            f"[{tag}] degenerate answer from {model or SMALL_MODEL} "
            f"({len(str(answer))} chars, prompt {len(prompt)} chars) — "
            f"retrying with different sampling"
        )
    current_model = model or SMALL_MODEL
    tier = _llm_tier_of_model(current_model)
    next_tier = next_llm_tier(tier)
    if next_tier:
        next_model, next_url, next_provider, next_key = _llm_tier_route(next_tier)
        if next_model and next_model != current_model:
            logger.warning(
                f"[{tag}] validation failed after a retry on {current_model} "
                f"({tier}) — escalating one tier to {next_model} ({next_tier})"
            )
            try:
                escalated = await get_llm_response(
                    prompt, system=system, model=next_model,
                    num_predict=num_predict, timeout=timeout,
                    options=EXTRACT_SAMPLING, label=tag, format=format,
                    base_url=next_url, provider=next_provider,
                    api_key=next_key,
                )
            except Exception as exc:
                logger.warning(
                    f"[{tag}] escalation to {next_model} failed: "
                    f"{type(exc).__name__}: {exc}"
                )
            else:
                answer = escalated
                if acceptable(answer):
                    logger.warning(
                        f"[{tag}] escalation to {next_model} recovered a usable answer"
                    )
                    return answer
    logger.warning(
        f"[{tag}] no usable answer after a retry — this window yields nothing. "
        f"A repeated `A A A` run or an empty answer here is the decode looping, "
        f"not a model that cannot read the text; check `docker exec ollama ollama ps` "
        f"(`100% CPU` means no GPU) before blaming the prompt"
    )
    return answer


# ---------------------------------------------------------------------------
# User extraction
# ---------------------------------------------------------------------------
def extract_user_from_headers(headers: dict) -> str:
    """Work out which vault a request is for.

    Precedence is the trust order, highest first:

      x-vault-user   stamped by McpAuthGuard *after* it authenticated the
                     request. VaultSessionMiddleware strips this header from
                     every inbound request, so a client cannot send its own
                     value — which is why it is allowed to win outright rather
                     than being treated as just another hint.
      Authorization: Bearer   a pre-shared key, resolved against the store.
      Authorization: Basic    the username only; the password is *not* verified
                     here. Anything needing proof verifies it first (McpAuthGuard
                     does, against htpasswd) and stamps x-vault-user.
      proxy identity headers    Remote-User and friends. These are trusted
                     because a reverse proxy is expected to set them, and they
                     are the weakest link in this function: a proxy that
                     forwards a client-supplied Remote-User hands anyone the
                     ability to name any user. Nginx overwrites it from
                     $remote_user; if yours does not, strip it there.
      "anonymous"   the no-evidence answer.

    Returning "anonymous" rather than rejecting is deliberate for the unverified
    callers, which is exactly why McpAuthGuard exists: on the MCP path a
    request that got this far has already been authenticated.
    """
    h = {k.lower(): v for k, v in headers.items()}

    verified = h.get("x-vault-user", "")
    if verified:
        return verified.strip()

    auth = h.get("authorization", "")
    if auth.lower().startswith("bearer "):
        try:
            token = auth.split(None, 1)[1].strip()
        except IndexError:
            token = ""
        if token:
            record = sessions.resolve_psk(token)
            if record:
                return record["user_id"]
        return "anonymous"

    if auth.lower().startswith("basic "):
        try:
            parts = auth.split()
            if len(parts) == 2:
                decoded = base64.b64decode(parts[1]).decode("utf-8")
                if ":" in decoded:
                    return decoded.split(":", 1)[0]
        except Exception:
            pass

    for name in ("remote-user", "x-remote-user", "x-user", "x-forwarded-user"):
        val = h.get(name)
        if val:
            return val

    return "anonymous"
