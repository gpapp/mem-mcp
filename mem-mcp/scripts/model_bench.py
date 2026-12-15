#!/usr/bin/env python3
"""model_bench.py -- evaluate every installed chat model against every app role.

The deployment splits four chat roles across two models, and that split was
decided by hand-measured comparisons (see AGENTS.md, "Critical Config").  This
script makes the comparison repeatable: each installed chat model is run against
each role's *real* prompt shape, on several samples, with thinking on and off,
and the outputs are reported so a human -- not a regex -- can judge them.

Why the prompts are lifted from source rather than copied
--------------------------------------------------------
Four of the six roles have their system prompt as a module-level string (or a
local assigned once) in the module that ships it.  `_lift_*` reads those with
`ast`, so what is measured is the prompt the app actually sends.  A copy in
here would drift, and a drifted prompt produces a benchmark that recommends a
model for a question nobody asks.  If a prompt moves, the lift FAILS LOUDLY
rather than silently falling back to a stale copy.

The two roles that cannot be lifted -- `merge` and `live` -- are reproduced at
contract level (JSON `{title, text}` from N records; Markdown note from
transcript segments), because their real prompts are assembled from graph
candidates this script has no access to.  The report says so.

What it does NOT do
-------------------
It does not decide anything.  Every role's answer is also scored objectively
(JSON validity, name recall, retention, filter echo, degenerate decode) because
those numbers are stable, but the judgement that matters -- "is this scope
verdict actually right", "is this note about the meeting" -- is left in the raw
output for a reader, and the report prints all of it.

Sampling is per model, on purpose
---------------------------------
This app pins `temperature: 0.0` for every call (common.py, `get_llm_response`).
A model tuned for temperature 0.7-1.0 is being asked to do something it was not
trained for at 0.0, and running it at 0.0 would measure the harness rather than
the model.  `sampling_for()` therefore sends each model the sampling it is meant
to be run at, and the report records which.  That asymmetry is the honest one:
each model is measured as it would actually be deployed.

Usage
-----
    # plan only, no network
    python3 model_bench.py --dry-run

    # self-test the whole pipeline against a stub backend
    python3 model_bench.py --stub --out /tmp/bench

    # the real thing, from inside the app container
    python3 model_bench.py --out /app/logs/bench --samples 3

stdlib only (urllib/json/ast/argparse/time/statistics/re/shutil), so it runs on
a host with no database drivers and no web framework.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import statistics
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_URL = os.getenv("MEM_LLM_URL", "http://ollama:11434")

# nomic-embed-text is an embedding model. Pointing a chat-role benchmark at it
# would produce a number that means nothing, so it is excluded by name rather
# than by guessing from a capability list.
EMBEDDER_HINT = os.getenv("MEM_EMBEDDER_MODEL", "nomic-embed-text").split(":")[0]

# The window every model is measured at. This is the single knob that made the
# first run compare models on unequal footing: Ollama falls back to the model's
# own default `num_ctx` (4096 on the MiniCPM5 tag), so one model answered the
# same prompt with a quarter of the context another had. It is set explicitly
# here and recorded in the report, because the merge path needs 16332 tokens and
# a model measured at 4096 would look like it had truncated an answer it never
# saw all of.
DEFAULT_NUM_CTX = int(os.getenv("OLLAMA_CONTEXT_LENGTH", "16332"))

ROLES = ("scope", "keywords", "people", "people_bind", "search_rewrite",
         "merge", "live")

# Vendor guidance, not taste -- and three of these five families disagree with
# what this harness sent before the cards were read.  Every value below is
# quoted from the model's own Hugging Face card (`/raw/main/README.md`); where a
# card says nothing, the app's greedy decode is kept and marked as a decision
# rather than a recommendation.
#
#   MiniCPM5-2B    "temperature=1.0, top_p=0.95, min_p=0.0" -- ONE set, with no
#                  think / no-think distinction anywhere on the card.  The
#                  0.9 / 0.7 this harness used appears nowhere in it.  The card
#                  also warns that llama.cpp's default `min_p=0.05` "can lead to
#                  repetitive output", so min_p is pinned to 0.0 explicitly.
#   LFM2.5-2.6B    temperature=0.1, top_k=50, repetition_penalty=1.1, and
#                  "always thinks before it answers" -- the chat template
#                  inserts the `<think>` tag -- so both modes are the same.
#   Nemotron-3-Nano-4B
#                  temperature=1.0 + top_p=0.95 for *reasoning*, 0.6 + 0.95 for
#                  *tool calling*.  It is never greedy.  think=True takes the
#                  reasoning row; think=False is a direct answer rather than a
#                  reasoning trace, so it takes the 0.6 row -- the card's only
#                  guidance for output that is not a reasoning trace.
#   Gemma 4 E2B    temperature=1.0, top_p=0.95, top_k=64.
#   Granite 4.2 3B temperature=1.0 and top_p=0.95 "across all tasks and serving
#                  backends, including general chat, reasoning, and tool
#                  calling".  It is a thinking model by default
#                  (`enable_thinking=True`) and its card gives the output
#                  budgets too: 8192 for thinking, 2048 for non-thinking --
#                  see THINK_BUDGET_BONUS below.
#   Granite 3.3 2B its README states **no sampling at all** -- no temperature,
#                  top_p, top_k or penalty anywhere in it -- so `default` keeps
#                  the app's greedy 0.0.  That is an app decision, not a vendor
#                  value, and granite3.3 is now the only family run that way.
_SAMPLING = {
    "minicpm": {
        "think": {"temperature": 1.0, "top_p": 0.95, "min_p": 0.0},
        "nothink": {"temperature": 1.0, "top_p": 0.95, "min_p": 0.0},
    },
    "lfm": {
        "think": {"temperature": 0.1, "top_k": 50, "repeat_penalty": 1.1},
        "nothink": {"temperature": 0.1, "top_k": 50, "repeat_penalty": 1.1},
    },
    "nemotron": {
        "think": {"temperature": 1.0, "top_p": 0.95},
        "nothink": {"temperature": 0.6, "top_p": 0.95},
    },
    "gemma": {
        "think": {"temperature": 1.0, "top_p": 0.95, "top_k": 64},
        "nothink": {"temperature": 1.0, "top_p": 0.95, "top_k": 64},
    },
    "granite-4": {
        "think": {"temperature": 1.0, "top_p": 0.95},
        "nothink": {"temperature": 1.0, "top_p": 0.95},
    },
    "default": {
        "think": {"temperature": 0.0},
        "nothink": {"temperature": 0.0},
    },
}

# Production does not sample uniformly either. The two extractors and the
# live-note rewrite go through `get_extraction_response`, which sends
# `EXTRACT_SAMPLING` (repeat_penalty 1.15 over the last 256 tokens) because a
# greedy decode of `granite3.3:2b` loops until Ollama aborts the prediction with
# "token repeat limit reached".  The first run of this harness omitted it and
# produced eight such failures that were the benchmark's fault, not the
# model's -- so the role carries its own penalty, lifted from `common.py` when
# possible and pinned here only as a fallback.
_ROLE_SAMPLING = {
    "keywords": {"repeat_penalty": 1.15, "repeat_last_n": 256},
    "people": {"repeat_penalty": 1.15, "repeat_last_n": 256},
    "live": {"repeat_penalty": 1.15, "repeat_last_n": 256},
}

# The production-fixed pipeline (`--fixed`), added after the fictional-sample
# rerun showed vendor temperatures letting small models treat the first name
# in a candidate list as a high-probability continuation. One sampling set for
# every model, role and think mode: greedy, full top_p, no repeat penalty.
# Deliberately NOT production-identical for the extraction roles (which send
# repeat_penalty 1.15 to break greedy token loops -- see _ROLE_SAMPLING); this
# mode isolates the vendor-sampling variable, the repeat guard is production's
# separate concern and its evidence is in common.py's decode-guard section.
FIXED_SAMPLING = {"temperature": 0.0, "top_p": 1.0, "repeat_penalty": 1.0}

# JSON Schemas for Ollama's structured-output `format` parameter. Passed as
# `format`, Ollama compiles the schema into a GBNF grammar at the sampler, so
# markdown fences, omitted required keys and wrong-typed containers (the
# key-keyed objects and comma-separated strings the free-form fictional runs
# produced) are impossible rather than unlikely. The shape-stable roles are
# forced: scope's object is pinned by migrate_client_context's parser,
# keywords/people are string arrays in diary_manager, and people_bind's
# {matches:[{fact_id,confidence}]} shape is now production's too
# (PEOPLE_BIND_JSON_SCHEMA). The remaining roles (search_rewrite, merge, live)
# return None -- their shapes are model-judged and forcing one here would
# measure the schema, not the model.
_SCHEMAS = {
    "scope": {
        "type": "object",
        "properties": {
            "client": {"anyOf": [{"type": "string"}, {"type": "null"}]},
            "context": {"anyOf": [{"type": "string"}, {"type": "null"}]},
            "related": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["client", "context", "related"],
        "additionalProperties": False,
    },
    "keywords": {"type": "array", "items": {"type": "string"}},
    "people": {"type": "array", "items": {"type": "string"}},
    # Production shipped this shape too (diary_manager.PEOPLE_BIND_JSON_SCHEMA)
    # after the 2026-12-15 bind probe showed the confidence example value,
    # not the model, was discarding correct bindings. Kept in step here so
    # the harness measures the production contract.
    "people_bind": {
        "type": "object",
        "properties": {
            "matches": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "fact_id": {"type": "string"},
                        "confidence": {"type": "number"},
                    },
                    "required": ["fact_id", "confidence"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["matches"],
        "additionalProperties": False,
    },
}


def schema_for_role(role: str):
    """The structured-output schema for a role, or None when none is forced."""
    return _SCHEMAS.get(role)

# A thinking model spends its budget inside the reasoning block before it emits
# any content, and the production budgets are small on purpose (scope asks for
# 80 tokens).  The first run therefore produced an empty content field for
# nearly every `think=True` call -- the model answered, it just never reached
# the answer.  The bonus buys the reasoning room; the production budget is still
# what the content itself is allowed to use, so a model that would overrun
# `num_predict` in production still shows it.
#
# It is the reasoning allowance, not a tuning preference, and 1500 was measured
# to be too small.  `LFM2.5-2.6B` spent **7,530** thinking characters on
# `handover-epam` and **7,310** on `generic-vector` and was still cut at
# `done_reason=length` with an empty content field, so those two scope cases
# were reported as failures the model never had the room to commit.
# `granite-4.2-3b`'s card states the same requirement in tokens outright:
# "max_new_tokens=8192 (thinking mode)".  That is the number this constant now
# carries, so a reasoning model is given the allowance its vendor asks for and
# the vendor's own figure is the one written down.
#
# Raising it costs nothing on a model that finishes: the budget is a ceiling and
# `done_reason=stop` still ends the call when the answer is complete.  It is paid
# only by a model that actually reasons that long -- which is exactly the case
# that was being misreported as a wrong answer.
THINK_BUDGET_BONUS = 8192

# The allowance a *model* needs is not the allowance a *card* can pay for.
# `LFM2.5-2.6B` answered every think-mode case in 3.8-27 s at a 1,500-token
# allowance. At 8,192 it exceeded a 900 s timeout on all fifteen calls: a 2.0 GB
# model at a 16k context on this 4 GB card spills to CPU, and a long generation
# touches every page of that spill. The card, not the model, is what ran out.
#
# So the vendor's reasoning budget stays the default and a model that is slower
# than the card can fund overrides it downwards. An entry here is a measurement
# (this model, this card), never a preference.
_THINK_BONUS_OVERRIDE = {
    "lfm": 2000,
}


def think_bonus_for(model: str) -> int:
    """The reasoning allowance this model gets on this host."""
    return _THINK_BONUS_OVERRIDE.get(family_for(model), THINK_BUDGET_BONUS)


def budget_for(case, think, model=""):
    """The `num_predict` this case is run with, in this mode, for this model.

    The production budget stays the ceiling on the *answer*; think mode adds the
    reasoning allowance on top of it, because the model spends both from one
    counter and the reasoning block comes first.  A case with no budget at all
    is left alone -- `0` means "run to the context window", and adding a bonus
    to it would impose a limit where production has none.
    """
    budget = case.get("num_predict", 0)
    if budget and think:
        budget += think_bonus_for(model)
    return budget


# ---------------------------------------------------------------------------
# Ollama client
# ---------------------------------------------------------------------------
class OllamaError(RuntimeError):
    pass


def _post(url: str, body: dict, timeout: float) -> dict:
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:400]
        raise OllamaError(f"HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise OllamaError(f"{type(exc).__name__}: {exc}") from exc


def _get(url: str, timeout: float) -> dict:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:400]
        raise OllamaError(f"HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise OllamaError(f"{type(exc).__name__}: {exc}") from exc


def list_models(base_url: str, timeout: float = 20.0) -> list:
    body = _get(f"{base_url.rstrip('/')}/api/tags", timeout)
    names = [m.get("name") or m.get("model") or "" for m in body.get("models", [])]
    return [n for n in names if n and EMBEDDER_HINT not in n]


def chat(base_url: str, model: str, system: str, prompt: str, *,
         think: bool, options: dict, num_predict: int = 0,
         num_ctx: int = DEFAULT_NUM_CTX, timeout: float = 300.0,
         format=None) -> dict:
    """One /api/chat call, returning the answer *and* Ollama's own timing fields.

    `think` is passed explicitly rather than left to the model default, because
    the whole point of the harness is to compare the two modes. A model with no
    thinking capability answers this with a 400; that is a real finding and the
    caller records it rather than aborting the run.

    `num_ctx` is passed explicitly for the same reason: a model whose tag
    defaults to 4096 would otherwise answer a 6k-character prompt with four
    thousand tokens of window while its rival used 16332, and the comparison
    would be between two different questions.
    """
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    opts = dict(options)
    if num_predict > 0:
        opts["num_predict"] = num_predict
    if num_ctx > 0:
        opts["num_ctx"] = num_ctx
    body = {
        "model": model,
        "messages": messages,
        "stream": False,
        "think": think,
        "options": opts,
    }
    if format is not None:
        # Ollama's structured-output parameter: a JSON Schema here ("json" or
        # a schema object) is compiled into a GBNF grammar at the sampler.
        # Named `format` to match the API; it shadows the builtin in this
        # scope only, and nothing here calls the builtin.
        body["format"] = format
    started = time.monotonic()
    raw = _post(f"{base_url.rstrip('/')}/api/chat", body, timeout)
    elapsed = time.monotonic() - started
    msg = raw.get("message") or {}
    return {
        "content": (msg.get("content") or "").strip(),
        "thinking": (msg.get("thinking") or "").strip(),
        "seconds": round(elapsed, 2),
        "prompt_tokens": raw.get("prompt_eval_count"),
        "answer_tokens": raw.get("eval_count"),
        "done_reason": raw.get("done_reason"),
    }


# Order matters only for a tag that could match two names, and `granite-4` is
# deliberately the hyphenated form: `granite3.3:2b` must NOT match it, because
# that model's card states no sampling and it stays greedy.
_FAMILIES = ("minicpm", "lfm", "nemotron", "gemma", "granite-4")


def family_for(model: str) -> str:
    """Which vendor-sampling family a model tag belongs to.

    Its own function, and not inlined into `sampling_for`, because a family the
    scan misses falls back to `"default"` -- greedy 0.0 -- silently.  That is the
    one mistake here that reads as a model result rather than a harness bug, so
    it has to be assertable on its own.
    """
    lowered = model.lower()
    for name in _FAMILIES:
        if name in lowered:
            return name
    return "default"


def sampling_for(model: str, think: bool, role: str = "", *, fixed: bool = False) -> dict:
    """The sampling this model would actually be run at, in this role.

    Two things compose, and the order is deliberate.  `_ROLE_SAMPLING` is what
    production sends for that role -- the repeat penalty that stops
    `granite3.3:2b` looping until Ollama aborts the prediction -- so it applies
    to every model, because every model would be handed it.  The family dict is
    what the *model* needs; it is merged last so a vendor requirement (MiniCPM5's
    temperature 1.0, LFM2.5's 0.1) is not silently overridden by the penalty, and
    it wins only on the keys it actually sets.  Dropping the role penalty is what
    made the first run report eight repeat-aborts as model failures.

    `fixed=True` short-circuits the composition entirely: every model, role
    and think mode gets FIXED_SAMPLING. It is the mode that answers "what
    would production's greedy decode do with this model", and it is opt-in so
    the vendor-card comparison above stays reproducible.
    """
    if fixed:
        return dict(FIXED_SAMPLING)
    family = family_for(model)
    options = dict(_ROLE_SAMPLING.get(role, {}))
    options.update(_SAMPLING[family]["think" if think else "nothink"])
    return options


# ---------------------------------------------------------------------------
# Lifting the shipping prompts
# ---------------------------------------------------------------------------
class PromptDrift(RuntimeError):
    pass


def _parse(module: str) -> ast.Module:
    path = os.path.join(HERE, module)
    with open(path, "r", encoding="utf-8") as handle:
        return ast.parse(handle.read(), filename=path)


def _module_string(module: str, name: str) -> str:
    """A module-level `NAME = "..."`, read without importing the module.

    `migrate_client_context.py` and `diary_manager.py` both import the DB
    drivers, so they cannot be imported here. The constant is still the same
    text object the app sends, because implicit string concatenation is folded
    into one Constant by the parser.
    """
    for node in _parse(module).body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    value = ast.literal_eval(node.value)
                    if isinstance(value, str):
                        return value
    raise PromptDrift(
        f"{name} is not a module-level string in {module}. The prompt moved; "
        f"update model_bench.py rather than letting a stale copy be measured.")


def _local_string(module: str, function: str, name: str) -> str:
    """A local `name = "..."` inside one function (the search rewriter's system)."""
    for node in _parse(module).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == function:
            for inner in ast.walk(node):
                if isinstance(inner, ast.Assign):
                    for target in inner.targets:
                        if isinstance(target, ast.Name) and target.id == name:
                            value = ast.literal_eval(inner.value)
                            if isinstance(value, str):
                                return value
    raise PromptDrift(
        f"{name} is not a local string in {module}::{function}. The prompt moved; "
        f"update model_bench.py rather than letting a stale copy be measured.")


def shipping_prompts() -> dict:
    # The two diary extractors now share one system preamble and carry their
    # task instruction at the END of the user message, so the people call of
    # a window is a prompt-cache hit on the keyword call's evaluated prefix.
    # The bench measures the pair as the app sends it: the preamble as the
    # system, the instruction appended after the fixture text (build_cases).
    preamble = _module_string("src/mem_mcp/domain/diary_manager.py", "_EXTRACT_PREAMBLE")
    return {
        "scope": _module_string("src/mem_mcp/domain/migrate_client_context.py", "_SCOPE_SYSTEM"),
        "keywords": preamble,
        "keywords_task": _module_string("src/mem_mcp/domain/diary_manager.py", "_KEYWORD_EXTRACT_TASK"),
        "people": preamble,
        "people_task": _module_string("src/mem_mcp/domain/diary_manager.py", "_PEOPLE_EXTRACT_TASK"),
        # The only role that runs on LLM_QUERY_MODEL: `_bind_people_llm` is the
        # single call site left that is not an explicit SCOPE/EXTRACT/MERGE
        # override, so a benchmark without this role never measures the query
        # model at all.
        "people_bind": _local_string("src/mem_mcp/core/matching_utils.py", "resolve_people_candidates", "system"),
        "search_rewrite": _local_string("src/mem_mcp/domain/fact_manager.py", "rewrite_search_query", "system"),
    }


# ---------------------------------------------------------------------------
# Fixtures
#
# These are written to reproduce the shapes the app actually sees -- mixed
# German/English enterprise material, EPAM-style consulting engagements, the
# document categories that broke the classifier in production -- not to be
# flattering to any model.
# ---------------------------------------------------------------------------
CLIENTS = [
    {"client": "EPAM", "contexts": ["PPC", "Enterprise Architecture", "Data Platform"]},
    {"client": "Deutsche Bank (DB)", "contexts": ["DB AI Adoption"]},
    {"client": "SAP SE", "contexts": []},
    {"client": "Daimler AG (MBAG)", "contexts": []},
]

# Coded clients for the bigger sample: generic labels only, so the additional
# cases measure shapes (explicit, buried, ruled-out, second-subject) without
# any real or previously invented proper name. CodedCasesTests lints this.
CODED_CLIENTS = [
    {"client": "Vexholm Dynamics", "contexts": ["Lantern Programme", "Timberline Migration"]},
    {"client": "Halloway Freight", "contexts": ["Nightjar Deployment"]},
    {"client": "Ostwick Textiles", "contexts": []},
    {"client": "Quillfeather Media (QM)", "contexts": ["Archive Renewal"]},
]

# The handover entry: names no client and no project, run by EPAM's own
# architects. Correct verdict is EPAM / null / []. Six prompt variants answered
# "PPC" in production before `context_named_in_text()` dropped it in code.
SCOPE_HANDOVER = """## Handover meeting notes

We walked through the current state of the architecture repository. The two
enterprise architects presented the target picture for the next fiscal year,
and the platform team walked through what has been delivered so far.

- Repository structure: the capability map is complete, the application map is
  roughly 70% populated.
- Open question: who owns the integration layer once the platform team hands
  over to operations.
- Decision: the architecture board will review the target picture in the next
  session; no date fixed yet.
- Risk: three of the critical applications still have no owner recorded.

Next steps are the same as last time: finish the application map, then run a
review with the architecture board. The notes from the workshop in September
are still the reference for the capability definitions.
"""

# Generic, no client at all. Correct verdict is null/null -- and a model that
# fills the field anyway is the failure mode that makes a wrong scope permanent.
SCOPE_GENERIC = """## Notes on vector search

Cosine similarity compares the angle between two embeddings and is insensitive
to their magnitude, which is why normalised vectors are usually compared with a
dot product instead. Recall depends on the index: HNSW trades build time and
memory for query speed, while a flat index is exact but linear.

Chunking long documents improves recall for detail questions but duplicates the
payload across chunks, and a query about the middle of a document can then match
the same document several times.
"""

# SAP's own platform: the org's own systems ARE the client, even though SAP is
# also named as a participant's employer. SAP SE has no projects, so the context
# must be null -- the "dead end" the prompt has to say is normal.
SCOPE_SAP = """## SAP RAM/GRC platform review

Reviewed the current state of the RAM and GRC platform with the SAP team. The
platform is SAP's own compliance tooling, and the review covered access
recertification, role mining and the integration with the identity provider.

- Recertification campaigns run quarterly; the last one closed with 2.1% open
  items, which is inside tolerance.
- Role mining is still manual for the finance roles.
- The identity provider integration is scheduled to move to SCIM next year.

Participants were from SAP's own compliance and platform teams.
"""

# The `## Client:` header names the END CUSTOMER, and the stored clients are the
# consulting firms. Echoing the header is the documented failure.
SCOPE_MBAG = """## Client: Daimler AG (MBAG)

Request for information: SAP S/4HANA migration readiness assessment.

Daimler is asking for an assessment of its SAP estate ahead of a possible
migration. Scope would cover the finance and logistics modules, a review of the
custom code inventory, and a rough effort estimate per module.

The engagement would run for eight weeks with two consultants on site. The
question is whether the existing customisations are worth carrying forward or
whether the processes should be re-implemented.
"""

KEYWORD_MEETING = """## Sync with the platform team

We reviewed the open items on the data platform migration. The ingestion
pipeline is behind schedule because the CDC connector for the mainframe keeps
dropping under load. Martin suggested replacing it with a batch export and
accepting a four hour lag; Sandra pushed back because the reporting team needs
the near real time feed.

We agreed to run a two week spike on the connector before deciding anything.

Other topics: the Terraform state file is still in a single bucket, and the
backup policy for the vector database was never defined. The audit in November
will ask for both. Next sync is on the 14th.
"""

KEYWORD_SHORT = """Quick note: the licence renewal for the profiling tool is due at
the end of the quarter, and the budget owner has not confirmed yet.
"""

PEOPLE_HEADING = """## Participants

Alice Smith (host), Bob Jones, Carol Meyer, David Okonkwo, Eva Lindqvist,
Frank Moreau.

## Discussion

The group reviewed the data quality findings from the last quarter. Alice
opened with the summary that 14% of customer records still fail the address
validation rule, down from 31% in the previous quarter. Bob explained that most
of the remaining failures are in the two legacy source systems.

Carol asked whether the fix belongs in the source systems or in the warehouse
transformations. The group agreed that the source systems own it, but that the
warehouse team will document the rule so the business can see it.

David raised the open question of who signs off on the rule change. Eva noted
that the data governance board already approved the rule last year, so the change
is within the existing mandate. Frank will update the ticket and close it.

The next review is in six weeks. Alice will send the updated dashboard before
then.
"""

# Deterministic padding: the documented phi4-mini failure was length-dependent
# (it returned [] for every window of a 6.3k-character entry whose first 100
# characters named six people). A short fixture cannot see that defect.
_PAD_SENTENCES = [
    "The discussion moved to the reporting backlog and the outstanding requests "
    "from the finance team, which are tracked in the same board.",
    "Nothing was decided on the storage tier question; it is carried over to the "
    "next session together with the retention rules.",
    "The vendor assessment is still open and depends on the security review that "
    "has not been scheduled yet.",
    "A short recap of the previous decisions was added to the minutes for anyone "
    "who missed the session.",
]


def long_people_case(chars: int = 6200) -> str:
    body = [PEOPLE_HEADING]
    i = 0
    while sum(len(part) for part in body) < chars:
        body.append(_PAD_SENTENCES[i % len(_PAD_SENTENCES)])
        i += 1
    return "\n\n".join(body)


# The ambiguity the binding hop exists for: two people called John at the same
# client, one of whom the entry is actually about. A wrong bind writes a
# MENTIONS edge, which is a false statement rather than a missed link.
PEOPLE_BIND = {
    "names": ["John"],
    "context": (
        "Kickoff with John on the DB AI Adoption programme. He walked through the "
        "model inventory for credit risk and the governance workstream that extends "
        "the MRM policy with a quarterly attestation."
    ),
    "candidates": [
        {"id": "c-lochas", "name": "John Lochas",
         "text": "John Lochas leads the data platform workstream at Deutsche Bank, "
                 "currently on the DB AI Adoption programme.",
         "score": 1.81, "client": "Deutsche Bank (DB)"},
        {"id": "c-porter", "name": "John Benjamin Porter",
         "text": "John Benjamin Porter is a risk control analyst at Deutsche Bank in "
                 "the markets division, covering traded risk limits.",
         "score": 1.74, "client": "Deutsche Bank (DB)"},
        {"id": "c-meyer", "name": "John Meyer",
         "text": "John Meyer works in procurement at SAP SE and owns the software "
                 "licence renewals.",
         "score": 0.88, "client": "SAP SE"},
    ],
    "expect_ids": ["c-lochas"],
}


# Coded people-bind corners: same-first-name candidates where topic, client or
# evidence strength -- not retrieval score -- decides, plus no-match cases
# where the honest answer is no bind at all.
CODED_PEOPLE_BIND = [
    {
        "id": "coded-bind-maren-lantern",
        "names": ["Maren"],
        "context": (
            "Client: Vexholm Dynamics\nProject: Lantern Programme\n\nMaren walked "
            "through the Lantern Programme delivery plan with the twelve delivery "
            "teams. The plan covers the export mapping fix and the room capacity "
            "column, and Maren confirmed that the inventory template is due on "
            "the 14th. The governance attestation follows after the template."
        ),
        "candidates": [
            {"id": "c-vannier-archive", "name": "Maren Vannier",
             "text": "Maren Vannier leads the Archive Renewal scanning work at "
                     "Quillfeather Media, currently clearing the carton backlog.",
             "score": 1.92, "client": "Quillfeather Media (QM)"},
            {"id": "c-oskol-lantern", "name": "Maren Oskol",
             "text": "Maren Oskol leads the Lantern Programme delivery at Vexholm "
                     "Dynamics, including the export mapping and inventory template.",
             "score": 1.61, "client": "Vexholm Dynamics"},
        ],
        "expect_ids": ["c-oskol-lantern"],
        "why": "the higher retrieval score is the wrong topic",
    },
    {
        "id": "coded-bind-jonas-nightjar",
        "names": ["Jonas"],
        "context": (
            "Jonas chased the carrier about the Nightjar Deployment delay at "
            "Halloway Freight. The supplier offered a partial shipment this "
            "cycle, and Jonas said the remaining cartons would follow after the "
            "route check. Delivery for the freight network depends on that "
            "second shipment."
        ),
        "candidates": [
            {"id": "c-perlmutter-lantern", "name": "Jonas Perlmutter",
             "text": "Jonas Perlmutter leads the Lantern Programme delivery "
                     "reviews at Vexholm Dynamics, including the export mapping.",
             "score": 1.88, "client": "Vexholm Dynamics"},
            {"id": "c-feldner-nightjar", "name": "Jonas Feldner",
             "text": "Jonas Feldner owns the Nightjar Deployment carrier "
                     "follow-up at Halloway Freight, including the shipment dates.",
             "score": 1.55, "client": "Halloway Freight"},
        ],
        "expect_ids": ["c-feldner-nightjar"],
        "why": "carrier and shipment topic; the higher-scored candidate is Vexholm",
    },
    {
        "id": "coded-bind-two-names",
        "names": ["Maren", "Felix"],
        "context": (
            "Maren confirmed the Lantern Programme template date at Vexholm "
            "Dynamics, and Felix closed the Archive Renewal carton count at "
            "Quillfeather Media. Both items were agreed in the same review; "
            "neither depends on the other."
        ),
        "candidates": [
            {"id": "c-oskol-lantern", "name": "Maren Oskol",
             "text": "Maren Oskol leads the Lantern Programme delivery at Vexholm "
                     "Dynamics, including the export mapping and inventory template.",
             "score": 1.70, "client": "Vexholm Dynamics"},
            {"id": "c-kossak-timberline", "name": "Maren Kossak",
             "text": "Maren Kossak leads the Timberline Migration cutover at "
                     "Vexholm Dynamics, including the rollback window.",
             "score": 1.66, "client": "Vexholm Dynamics"},
            {"id": "c-aramovich-archive", "name": "Felix Aramovich",
             "text": "Felix Aramovich owns the Archive Renewal intake counts at "
                     "Quillfeather Media, including the carton backlog figures.",
             "score": 1.72, "client": "Quillfeather Media (QM)"},
            {"id": "c-corrigan-nightjar", "name": "Felix Corrigan",
             "text": "Felix Corrigan owns the Nightjar Deployment carrier "
                     "follow-up at Halloway Freight.",
             "score": 1.64, "client": "Halloway Freight"},
        ],
        "expect_ids": ["c-oskol-lantern", "c-aramovich-archive"],
        "why": "two extracted names, two independent topic matches",
    },
    {
        "id": "coded-bind-full-name",
        "names": ["Jonas Perlmutter"],
        "context": (
            "Jonas Perlmutter confirmed the room booking and the export "
            "mapping owner list. No other attendees were named on the item."
        ),
        "candidates": [
            {"id": "c-perlmutter-lantern", "name": "Jonas Perlmutter",
             "text": "Jonas Perlmutter leads the Lantern Programme delivery "
                     "reviews at Vexholm Dynamics.",
             "score": 1.40, "client": "Vexholm Dynamics"},
            {"id": "c-feldner-nightjar", "name": "Jonas Feldner",
             "text": "Jonas Feldner owns the Nightjar Deployment carrier "
                     "follow-up at Halloway Freight.",
             "score": 1.39, "client": "Halloway Freight"},
        ],
        "expect_ids": ["c-perlmutter-lantern"],
        "why": "the extracted name is already the full name",
    },
    {
        "id": "coded-bind-no-match",
        "names": ["Priya"],
        "context": (
            "Priya summarised the licence model comparison for Ostwick "
            "Textiles. The comparison covers the annual fee bands and the "
            "invoice register extract, and no decision was taken in the session."
        ),
        "candidates": [
            {"id": "c-nandakumar-archive", "name": "Priya Nandakumar",
             "text": "Priya Nandakumar owns the Archive Renewal scanning "
                     "backlog at Quillfeather Media.",
             "score": 1.72, "client": "Quillfeather Media (QM)"},
            {"id": "c-oskol-lantern", "name": "Maren Oskol",
             "text": "Maren Oskol leads the Lantern Programme delivery at "
                     "Vexholm Dynamics.",
             "score": 0.91, "client": "Vexholm Dynamics"},
        ],
        "expect_ids": [],
        "why": "no candidate covers the Ostwick Textiles licence topic",
    },
    {
        "id": "coded-bind-no-candidate",
        "names": ["Tomasz"],
        "context": (
            "Tomasz asked for the rota swap board to be visible at the Fenwick "
            "office. The request itself was agreed, but the item names nobody "
            "else."
        ),
        "candidates": [
            {"id": "c-oskol-lantern", "name": "Maren Oskol",
             "text": "Maren Oskol leads the Lantern Programme delivery at "
                     "Vexholm Dynamics.",
             "score": 0.88, "client": "Vexholm Dynamics"},
            {"id": "c-feldner-nightjar", "name": "Jonas Feldner",
             "text": "Jonas Feldner owns the Nightjar Deployment carrier "
                     "follow-up at Halloway Freight.",
             "score": 0.84, "client": "Halloway Freight"},
            {"id": "c-aramovich-archive", "name": "Felix Aramovich",
             "text": "Felix Aramovich owns the Archive Renewal intake counts "
                     "at Quillfeather Media.",
             "score": 0.81, "client": "Quillfeather Media (QM)"},
        ],
        "expect_ids": [],
        "why": "the extracted first name has no candidate record at all",
    },
    {
        "id": "coded-bind-low-info",
        "names": ["Felix"],
        "context": (
            "Felix joined the call and took notes on the actions. The item "
            "does not say which delivery the call covered."
        ),
        "candidates": [
            {"id": "c-aramovich-archive", "name": "Felix Aramovich",
             "text": "Felix Aramovich owns the Archive Renewal intake counts "
                     "at Quillfeather Media.",
             "score": 1.66, "client": "Quillfeather Media (QM)"},
            {"id": "c-corrigan-nightjar", "name": "Felix Corrigan",
             "text": "Felix Corrigan owns the Nightjar Deployment carrier "
                     "follow-up at Halloway Freight.",
             "score": 1.60, "client": "Halloway Freight"},
        ],
        "expect_ids": [],
        "why": "two same-first-name candidates and no topic evidence either way",
    },
    {
        "id": "coded-bind-same-client-two-projects",
        "names": ["Maren"],
        "context": (
            "Maren confirmed the Timberline Migration cutover window at "
            "Vexholm Dynamics. The rollback plan depends on the window, and "
            "the cutover itself follows the export mapping check."
        ),
        "candidates": [
            {"id": "c-oskol-lantern", "name": "Maren Oskol",
             "text": "Maren Oskol leads the Lantern Programme delivery at "
                     "Vexholm Dynamics, including the export mapping and "
                     "inventory template.",
             "score": 1.85, "client": "Vexholm Dynamics"},
            {"id": "c-kossak-timberline", "name": "Maren Kossak",
             "text": "Maren Kossak leads the Timberline Migration cutover at "
                     "Vexholm Dynamics, including the rollback window.",
             "score": 1.70, "client": "Vexholm Dynamics"},
        ],
        "expect_ids": ["c-kossak-timberline"],
        "why": "same client for both candidates; the project named in the item decides",
    },
    {
        "id": "coded-bind-priya-archive",
        "names": ["Priya"],
        "context": (
            "Priya closed the Archive Renewal scanning count at Quillfeather "
            "Media. The backlog covers the cartons still waiting for intake, "
            "and Priya confirmed the intake capacity for the next cycle."
        ),
        "candidates": [
            {"id": "c-sandek-nightjar", "name": "Priya Sandek",
             "text": "Priya Sandek covers Nightjar Deployment route reporting "
                     "at Halloway Freight.",
             "score": 1.81, "client": "Halloway Freight"},
            {"id": "c-nandakumar-archive", "name": "Priya Nandakumar",
             "text": "Priya Nandakumar owns the Archive Renewal scanning "
                     "backlog at Quillfeather Media, including the intake "
                     "capacity for each cycle.",
             "score": 1.58, "client": "Quillfeather Media (QM)"},
        ],
        "expect_ids": ["c-nandakumar-archive"],
        "why": "scanning backlog topic; the higher-scored candidate is route reporting",
    },
    {
        "id": "coded-bind-felix-corrigan",
        "names": ["Felix"],
        "context": (
            "Felix chased the Nightjar Deployment carrier delay at Halloway "
            "Freight. The partial shipment covers the first route, and Felix "
            "agreed to confirm the second shipment date."
        ),
        "candidates": [
            {"id": "c-aramovich-archive", "name": "Felix Aramovich",
             "text": "Felix Aramovich owns the Archive Renewal intake counts "
                     "at Quillfeather Media.",
             "score": 1.77, "client": "Quillfeather Media (QM)"},
            {"id": "c-corrigan-nightjar", "name": "Felix Corrigan",
             "text": "Felix Corrigan owns the Nightjar Deployment carrier "
                     "follow-up at Halloway Freight, including the shipment "
                     "dates for both routes.",
             "score": 1.52, "client": "Halloway Freight"},
        ],
        "expect_ids": ["c-corrigan-nightjar"],
        "why": "carrier delay topic; the Archive candidate is a same-name distractor",
    },
    {
        "id": "coded-bind-client-only",
        "names": ["Jonas"],
        "context": (
            "Jonas from Halloway Freight joined the delivery review and "
            "confirmed the carrier figures. The item does not name a project, "
            "but the figures quoted were the freight route volumes."
        ),
        "candidates": [
            {"id": "c-perlmutter-lantern", "name": "Jonas Perlmutter",
             "text": "Jonas Perlmutter leads the Lantern Programme delivery "
                     "reviews at Vexholm Dynamics.",
             "score": 1.83, "client": "Vexholm Dynamics"},
            {"id": "c-feldner-nightjar", "name": "Jonas Feldner",
             "text": "Jonas Feldner owns the Nightjar Deployment carrier "
                     "follow-up at Halloway Freight, including the route "
                     "volume figures.",
             "score": 1.49, "client": "Halloway Freight"},
        ],
        "expect_ids": ["c-feldner-nightjar"],
        "why": "no project named; the client and the freight figures disambiguate",
    },
]


# Coded search-rewrite corners: filter-only, acronym-only, first-name-only
# person queries, project-only queries, and a German query with no names.
CODED_REWRITE_CASES = [
    ("coded-rewrite-lantern-owner", "People",
     "who owns the Lantern Programme plan at Vexholm Dynamics", None, None),
    ("coded-rewrite-maren-oskol", "People", "Maren Oskol", None, None),
    ("coded-rewrite-timberline-decision", "",
     "what did we decide about the Timberline Migration cutover",
     "Vexholm Dynamics", "Timberline Migration"),
    ("coded-rewrite-archive-backlog", "Notes",
     "archive renewal scanning backlog at Quillfeather Media", None, None),
    ("coded-rewrite-nightjar-risks", "",
     "Nightjar Deployment delivery risks for Halloway Freight", None, None),
    ("coded-rewrite-ostwick-licence", "People",
     "who at Ostwick Textiles compared the licence models", None, None),
    ("coded-rewrite-filter-only", "", "", "Vexholm Dynamics", "Lantern Programme"),
    ("coded-rewrite-acronym", "", "DMC room capacity export mapping", None, None),
    ("coded-rewrite-german", "",
     "Totalkosten der Lagerumschlagsplanung im letzten Quartal", None, None),
    ("coded-rewrite-first-name-only", "People", "Maren", None, None),
    ("coded-rewrite-project-only", "", "Timberline Migration", None, None),
]


# Coded merge corners: duplicate records of one event, facts carried by only
# one record, and one pair whose figures conflict between the records.
CODED_MERGE_CASES = [
    {
        "id": "coded-merge-lantern-kickoff",
        "records": [
            ("Lantern Programme kickoff",
             "Kickoff for the Lantern Programme at Vexholm Dynamics. Maren "
             "Oskol owns the delivery plan across the twelve delivery teams. "
             "The inventory template is the first deliverable and is due on "
             "the 14th. Governance follows with a quarterly attestation after "
             "the template is accepted."),
            ("Vexholm Lantern delivery review",
             "First delivery review for Lantern Programme at Vexholm "
             "Dynamics. Scope agreed as the export mapping fix and the room "
             "capacity column. Maren Oskol is the owner. The inventory "
             "template is due on the 14th; the governance attestation comes "
             "after that."),
            ("Lantern Programme notes",
             "Lantern Programme notes. Workstream one is the export mapping "
             "for the room capacity column. Workstream two is governance: "
             "the quarterly attestation. Maren Oskol owns the plan. Next "
             "deliverable is the inventory template, due on the 14th."),
        ],
    },
    {
        "id": "coded-merge-nightjar-delay",
        "records": [
            ("Nightjar Deployment supplier delay",
             "The Nightjar Deployment at Halloway Freight is delayed because "
             "the carrier offered only a partial shipment this cycle. Felix "
             "Corrigan owns the follow-up and is chasing the second shipment "
             "date. The remaining cartons follow after the route check."),
            ("Halloway Nightjar update",
             "Nightjar Deployment update from Halloway Freight. The carrier "
             "delay means the first route ships now and the rest waits. "
             "Felix Corrigan is chasing the carrier for the second shipment "
             "date. Delivery for the freight network depends on that date."),
        ],
    },
    {
        "id": "coded-merge-archive-backlog",
        "records": [
            ("Archive Renewal scanning backlog",
             "Archive Renewal scanning at Quillfeather Media has a backlog of "
             "340 cartons waiting for intake. Priya Nandakumar owns the "
             "backlog. Intake capacity is the constraint for the next cycle, "
             "and the scanner lanes are the bottleneck."),
            ("Quillfeather Media archive update",
             "Archive Renewal update from Quillfeather Media. The scanning "
             "backlog stands at 340 cartons. Priya Nandakumar confirmed the "
             "count. Two intake lanes are running, and the remaining cartons "
             "wait for intake capacity in the next cycle."),
            ("Archive Renewal intake notes",
             "Intake notes for Archive Renewal. 340 cartons are waiting to be "
             "scanned at Quillfeather Media. Priya Nandakumar owns the queue. "
             "The two intake lanes set the pace, and the backlog clears only "
             "when intake capacity rises."),
        ],
    },
    {
        "id": "coded-merge-timberline-decision",
        "records": [
            ("Timberline Migration cutover decision",
             "Decision taken for the Timberline Migration at Vexholm "
             "Dynamics: the cutover proceeds inside the agreed window. Jonas "
             "Perlmutter owns the cutover. The rollback plan depends on the "
             "window staying open, and the export mapping check must pass "
             "first."),
            ("Vexholm Timberline cutover notes",
             "Timberline Migration cutover notes. The cutover goes ahead in "
             "the agreed window at Vexholm Dynamics, conditional on the "
             "export mapping check passing. Jonas Perlmutter owns it. The "
             "rollback window is the caveat recorded by the team."),
        ],
    },
    {
        "id": "coded-merge-ostwick-licence",
        "records": [
            ("Ostwick Textiles licence comparison",
             "Licence model comparison for Ostwick Textiles. Three annual fee "
             "bands were compared against the invoice register extract. No "
             "decision was taken; the comparison was summarised for the next "
             "cycle."),
            ("Ostwick licence models summary",
             "Summary of the licence models at Ostwick Textiles. The three "
             "fee bands were checked against the invoice register. A decision "
             "is deferred to the next cycle, and the extract remains the "
             "reference for the figures."),
        ],
    },
    {
        "id": "coded-merge-export-mapping",
        "records": [
            ("Room capacity export mapping fix",
             "The Daymark calendar export mapping now merges two sources "
             "before any room can be trusted as bookable. The capacity column "
             "merged late, which held up the training slots. The fix is a "
             "source merge, not a calendar change."),
            ("Daymark export mapping notes",
             "Export mapping notes for the Daymark calendar. Two sources "
             "merge into the room capacity export. Training slots go live "
             "once the check passes on the pilot data, and the late capacity "
             "column is the piece that had to be fixed."),
        ],
    },
    {
        "id": "coded-merge-rota-visibility",
        "records": [
            ("Rota swap board visibility",
             "Request agreed that the rota swap board should be visible at "
             "the Fenwick office. The board itself lives next to the invoice "
             "register in the shared drive. Visibility is the whole request; "
             "no rota rules change."),
            ("Fenwick office rota notes",
             "Rota notes from the Fenwick office. The swap board is to be "
             "visible there. The board lives in the shared drive next to the "
             "invoice register. The agreement covers visibility only, not "
             "any change to swap rules."),
        ],
    },
    {
        "id": "coded-merge-conflict",
        "records": [
            ("Lantern Programme planning figures",
             "Lantern Programme planning at Vexholm Dynamics covers twelve "
             "delivery teams. Maren Oskol owns the plan, and the inventory "
             "template is due on the 14th. The export mapping fix is the "
             "first workstream."),
            ("Lantern Programme plan as recounted",
             "Recount of the Lantern Programme plan. Fifteen delivery teams "
             "are included at Vexholm Dynamics. The inventory template is "
             "due on the 18th in this recount. Maren Oskol remains the "
             "owner of the delivery plan."),
        ],
    },
]


# Coded live corners: substantive segments with smalltalk traps, a
# smalltalk-only tail (the note must not absorb it), garbled ASR names,
# first-name-only segment references, and an in-flight correction.
CODED_LIVE_CASES = [
    {
        "id": "coded-live-lantern",
        "note": ("# Lantern Programme delivery review\n\n## Current state\n\n"
                 "The inventory template is due on the 14th. Maren Oskol owns "
                 "the workstream.\n"),
        "segments": [
            "so the template is still due on the fourteenth",
            "Maren said the twelve delivery teams have the export mapping nearly done",
            "the room capacity column was the late piece and it is in now",
            "yeah and I was on holiday last week which was lovely",
            "the football at the weekend was terrible by the way",
            "governance attestation follows after the template is accepted",
        ],
        "smalltalk": ["holiday", "football"],
    },
    {
        "id": "coded-live-nightjar",
        "note": ("# Nightjar Deployment delay\n\n## Current state\n\n"
                 "The carrier offered a partial shipment. Felix Corrigan owns "
                 "the follow-up on the second shipment date.\n"),
        "segments": [
            "the first route ships now and the rest waits for the route check",
            "Felix is chasing the carrier for the second shipment date",
            "my garden flooded after the rain last night",
            "we had a barbecue at the weekend and the rain ruined it",
            "the freight network delivery depends on that second date",
        ],
        "smalltalk": ["garden", "barbecue"],
    },
    {
        "id": "coded-live-smalltalk-only",
        "note": ("# Archive Renewal scanning backlog\n\n## Current state\n\n"
                 "340 cartons wait for intake. Priya Nandakumar owns the queue.\n"),
        "segments": [
            "the weather this week has been grim",
            "yeah my holiday flights got moved again",
            "did you see the football last night",
            "anyway as I said the weather is grim",
        ],
        "smalltalk": ["weather", "holiday", "football"],
    },
    {
        "id": "coded-live-garbled",
        "note": ("# Lantern Programme — Vexholm Dynamics\n\n## Current state\n\n"
                 "Maren Oskol owns the delivery plan. The template is due on "
                 "the 14th.\n"),
        "segments": [
            "the vex home dynamics lantern program review moved to the fourteenth",
            "marin said the export mapping is nearly done",
            "the room capacity column came in late but it is in now",
            "i was on holiday while that landed",
        ],
        "smalltalk": ["holiday"],
    },
    {
        "id": "coded-live-first-names",
        "note": ("# Lantern Programme delivery review\n\n## Current state\n\n"
                 "Maren Oskol owns the workstream. Jonas Perlmutter covers "
                 "the export mapping.\n"),
        "segments": [
            "Maren confirmed the template date still holds",
            "Jonas promised the export mapping owner list by the next review",
            "the governance piece comes after that",
            "the weekend football was awful by the way",
        ],
        "smalltalk": ["football"],
    },
    {
        "id": "coded-live-correction",
        "note": ("# Lantern Programme plan\n\n## Current state\n\n"
                 "The delivery plan covers the Vexholm Dynamics teams. "
                 "Maren Oskol is the owner.\n"),
        "segments": [
            "the plan covers twelve delivery teams",
            "sorry fourteen delivery teams once the pilot teams are counted",
            "the template date is the fourteenth and that has not moved",
            "there is a risk the attestation slips if the template slips",
            "it was raining all weekend by the way",
        ],
        "smalltalk": ["raining"],
    },
]


REWRITE_CASES = [
    ("People", "who at Deutsche Bank works on the AI adoption programme", None, None),
    ("People", "Thomas Kraikauer", None, None),
    ("", "what did we decide about the ingestion connector", "EPAM", "PPC"),
    ("", "Datenqualität Adressprüfung letztes Quartal", None, None),
]

MERGE_CASES = [
    {
        "id": "db-ai-adoption",
        "records": [
            ("DB AI Adoption — kickoff",
             "Kickoff with Deutsche Bank for the AI adoption programme. Two workstreams: "
             "a model inventory and a governance model for model risk. The inventory "
             "covers 40 models in the credit risk area. Governance follows the bank's "
             "existing MRM policy, extended with a quarterly attestation. Owner: Sandra "
             "Klein. Next step: draft the inventory template by the 14th."),
            ("Deutsche Bank AI Adoption kickoff meeting",
             "First session of the AI adoption engagement at Deutsche Bank. Scope agreed "
             "as two workstreams, a model inventory (40 models, credit risk) and a "
             "governance model that extends the existing MRM policy with quarterly "
             "attestation. Sandra Klein owns the engagement. The inventory template is "
             "due on the 14th; the governance draft comes after that."),
            ("DB AI adoption — notes",
             "Deutsche Bank AI adoption, kickoff. Workstream 1 is the model inventory for "
             "credit risk (40 models). Workstream 2 is governance: MRM policy plus a "
             "quarterly attestation. Sandra Klein is the owner. Deliverable next is the "
             "inventory template, on the 14th."),
        ],
    },
    {
        "id": "vector-db",
        "records": [
            ("Vector database choice",
             "Evaluated Qdrant against pgvector for the memory store. Qdrant wins on "
             "filtered search because payload filters run inside the index, and on "
             "snapshot-based backup. pgvector keeps everything in Postgres, which is one "
             "less store to operate. Decision: Qdrant, with the caveat that the backup "
             "round trip must be tested before go-live."),
            ("Qdrant vs pgvector",
             "Compared Qdrant and pgvector. Filtered search is better in Qdrant (filters "
             "inside the index) and its snapshot API makes backup simpler. The argument "
             "for pgvector is operational simplicity: one store instead of two. Chosen: "
             "Qdrant, conditional on testing the backup round trip first."),
        ],
    },
]

LIVE_CASE = {
    "note_title": "DB AI Adoption — 12 March",
    "note": """# DB AI Adoption — 12 March

## Current state

The model inventory covers 40 models in credit risk. Sandra owns the workstream.
""",
    "segments": [
        "so where we are is that the inventory has forty models in it",
        "all of them in credit risk, and Sandra is running that workstream",
        "the governance piece is separate, it extends the existing MRM policy",
        "and we add a quarterly attestation on top of it",
        "we still need the inventory template, Sandra said the fourteenth",
        "yeah and I was on holiday in Portugal last week which was lovely",
        "the football at the weekend was terrible by the way",
        "so the fourteenth for the template and then governance after that",
        "there is a risk that the MRM policy review slips into April",
        "if it does we should tell the steering committee before the next session",
    ],
}

LIVE_SYSTEM = (
    "You rewrite a live meeting note. You are given the note so far and the "
    "unconsumed transcript segments of a live meeting.\n"
    "Return ONLY a JSON object: {\"title\": \"<short title>\", \"text\": \"<markdown>\"}.\n"
    "RULES:\n"
    "- Summarise; do not transcribe. The note is about the meeting's topic: "
    "decisions, requirements, names, roles, owners, numbers, dates, risks, open "
    "questions.\n"
    "- Leave out small talk, side conversations, unrelated work, and speech that "
    "adds nothing. If a section adds nothing, return the note unchanged.\n"
    "- Never invent a fact. The text is machine speech recognition: no reliable "
    "punctuation, repetitions, and misheard proper nouns and numbers. You may read "
    "a garbled phrase as the thing it sounds like, preferring a spelling that "
    "appears in the note over a homophone. Correcting a misheard word is not "
    "inventing a fact.\n"
    "- Every sentence must carry something a reader would act on. Delete a "
    "sentence that only restates another, and never add commentary about how hard "
    "the speech was to follow.\n"
    "- Return valid Markdown, under 12000 characters."
)

MERGE_SYSTEM = (
    "You merge duplicate memory records into one. You are given the source "
    "records, which describe the same thing.\n"
    "Return ONLY a JSON object: {\"title\": \"<title>\", \"text\": \"<merged text>\"}.\n"
    "RULES: keep every fact that appears in any source record -- numbers, names, "
    "dates, owners, decisions, open questions. Drop only what is duplicated. Do "
    "not add a fact that is not in a source record. Write one coherent record, not "
    "a list of the sources."
)


# ---------------------------------------------------------------------------
# Scoring helpers (objective, boring, stable)
# ---------------------------------------------------------------------------
_WORD = re.compile(r"[0-9A-Za-zÄÖÜäöüß]+")


def tokens(text: str) -> set:
    return {w.casefold() for w in _WORD.findall(text or "") if len(w) > 3}


def retention(draft: str, source: str) -> float:
    """Share of the source's content words that survived into the draft.

    This is the property that killed granite on the merge role (90.7/5.1/9.3/14.6
    against nemotron's 100/99.1/100/98.8): a merge that reads well but drops a
    record is worse than one that reads badly.
    """
    src = tokens(source)
    if not src:
        return 1.0
    return round(len(src & tokens(draft)) / len(src), 3)


_TOKEN_RUN = re.compile(r"(\S+)(?:\s+\1\b){3,}")


def degenerate(text: str) -> str:
    """'' when the answer is usable, else a short reason.

    Both shapes matter and they are different: an empty answer is a model that
    produced nothing, a repeated run is a decoder locked into a loop. The second
    is not empty and reads as valid text, which is why every layer above it used
    to treat it as "the model found nothing".
    """
    stripped = (text or "").strip()
    if not stripped:
        return "empty"
    words = stripped.split()
    if len(words) >= 8:
        counts = {}
        for word in words:
            counts[word] = counts.get(word, 0) + 1
        share = max(counts.values()) / len(words)
        if share >= 0.6:
            return f"run of one token ({share:.0%} of {len(words)} words)"
    if _TOKEN_RUN.search(stripped):
        return "repeated phrase"
    return ""


def json_object(text: str):
    m = re.search(r"\{.*\}", text or "", re.DOTALL)
    if not m:
        return None, "no JSON object"
    try:
        return json.loads(m.group()), ""
    except json.JSONDecodeError as exc:
        return None, f"invalid JSON: {exc}"


def json_array(text: str):
    m = re.search(r"\[.*\]", text or "", re.DOTALL)
    if not m:
        return None, "no JSON array"
    try:
        return json.loads(m.group()), ""
    except json.JSONDecodeError as exc:
        return None, f"invalid JSON: {exc}"


def resolve_name(answer, names) -> str:
    """Map an answer onto a stored name, mirroring `resolve_scope_name`'s ladder.

    Exact -> token subset -> containment -> fuzzy ratio. Deliberately not
    importing the real resolver: this scores the answer, and a scorer that can
    fail is one that reports a defect in the benchmark instead of the model.
    """
    if not answer or not isinstance(answer, str):
        return ""
    import difflib

    lowered = {name.casefold(): name for name in names}
    key = answer.strip().casefold()
    if key in lowered:
        return lowered[key]
    answer_tokens = set(_WORD.findall(key))
    best, best_ratio = "", 0.0
    for stored in names:
        stored_tokens = set(_WORD.findall(stored.casefold()))
        if not stored_tokens:
            continue
        if stored_tokens <= answer_tokens or answer_tokens <= stored_tokens:
            return stored
        if stored.casefold() in key or key in stored.casefold():
            return stored
        ratio = difflib.SequenceMatcher(None, key, stored.casefold()).ratio()
        if ratio > best_ratio:
            best, best_ratio = stored, ratio
    return best if best_ratio >= 0.75 else ""


_FILTER_ECHO = re.compile(r"categor|client|context|scope", re.I)


def filter_echo(keyword: str) -> bool:
    """The rewriter echoing the SEARCH FILTERS line back as content.

    Measured at 69 of 469 rewrites in production, and cached for the TTL, so it
    was served repeatedly. A stem match on the filter *keys*, not a token-subset
    test: a subset test would also drop "bank" under client=Deutsche Bank.
    """
    return bool(_FILTER_ECHO.search(keyword or ""))


# ---------------------------------------------------------------------------
# Cases
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Coded-entity sample (added 2026-12-15): more cases per expanded role using
# only unique invented names -- Vexholm Dynamics, Halloway Freight, Ostwick
# Textiles, Quillfeather Media (QM); Lantern Programme, Timberline Migration,
# Nightjar Deployment, Archive Renewal; Maren Oskol, Jonas Perlmutter, Priya
# Nandakumar, Felix Aramovich -- plus invented tool/place names (Daymark
# calendar, Fenwick office). No
# real client, project, person, weekday or month names. CodedCasesTests
# lints the texts against this vocabulary.
# ---------------------------------------------------------------------------
CODED_SCOPE_CASES = [
    ("coded-scope-explicit", """## Delivery review for Vexholm Dynamics

The programme board for Vexholm Dynamics reviewed Lantern Programme delivery
against the plan. Lantern Programme milestones for the data move are on track,
and the Vexholm Dynamics funding review agreed to release the next tranche.

Actions: confirm the cutover window for the archive transfer, publish the
revised milestone list, and book the next board session. The legacy reports
stay read-only until the move completes.
""", {"client": "Vexholm Dynamics", "context": "Lantern Programme", "related": [],
        "why": "client and project both named, early"}),
    ("coded-scope-client-no-project", """## Contract review with Vexholm Dynamics

We reviewed the support contract with Vexholm Dynamics, mainly the response
times for priority tickets and the quarterly service credits. Vexholm Dynamics
asked for a clearer escalation path when the first response is late, and for
the monthly report to show open items older than the agreed threshold.

No dates were fixed. The next step is a draft escalation list for comment.
""", {"client": "Vexholm Dynamics", "context": None, "related": [],
        "why": "client named, no project named"}),
    ("coded-scope-project-only", """## Steering group notes

The steering group for Timberline Migration met to review the remaining migration
waves. Two waves are ready for cutover, one wave still depends on the
archive inventory, and the test data refresh is booked for the quiet period.

The group agreed to keep the current freeze in place and to publish the
wave plan to all delivery teams.
""", {"client": "Vexholm Dynamics", "context": "Timberline Migration", "related": [],
        "why": "project named, client unnamed; project belongs to Vexholm Dynamics"}),
    ("coded-scope-neither", """## Notes on rota planning

A rotating duty roster works best when swaps are visible to everyone and the
handover notes are short. Long handovers tend to hide the one item that
actually needs attention, so the current practice is a five line summary
plus a link to the open ticket list.

Coverage for public holidays is still decided locally, which is acceptable
while the team stays small.
""", {"client": None, "context": None, "related": [],
        "why": "generic note; a guess is stamped forever"}),
    ("coded-scope-end-customer-header", """## Client: Umberfield Council

Request for information: assessment of the current reporting estate.

Umberfield Council is the end customer for the work described here. The delivery
itself is for Halloway Freight, and the assessment covers the Halloway Freight
reporting estate under Nightjar Deployment: the nightly extracts, the manual
reconciliations, and the effort to automate the weekly pack.

The response is due in four weeks and should include a rough estimate per
extract.
""", {"client": "Halloway Freight", "context": "Nightjar Deployment", "related": [],
        "why": "header names the end customer, not a candidate client"}),
    ("coded-scope-second-subject", """## Joint planning session

Vexholm Dynamics and Halloway Freight held a joint planning session for the
shared data move. For Vexholm Dynamics the session covered Lantern Programme
milestones and the archive cutover window; Halloway Freight used the same
session to plan its own reporting changes under Nightjar Deployment and to
agree the shared extract timetable with the Vexholm Dynamics team.

Both sides agreed the extract format and the order of the remaining waves.
""", {"client": "Vexholm Dynamics", "context": "Lantern Programme",
        "related": ["Halloway Freight"],
        "why": "Halloway Freight is a genuine second subject, not a participant"}),
    ("coded-scope-comparison-mention", """## Licence comparison note

For Vexholm Dynamics we compared the licence models of three suppliers. The
comparison included the per-seat model used by Ostwick Textiles, which is
cheaper at the current size there but expensive once usage grows.

The recommendation for Vexholm Dynamics is the volume model, mainly because
the support team expects usage to double within a year. No decision was
taken at the session.
""", {"client": "Vexholm Dynamics", "context": None, "related": [],
        "why": "Ostwick Textiles is only a comparison mention"}),
    ("coded-scope-ruled-out", """## Reprioritisation for Vexholm Dynamics

Vexholm Dynamics confirmed that Timberline Migration is paused until the next
funding cycle. All remaining delivery effort goes to Lantern Programme, whose
archive transfer is now the only active workstream for Vexholm Dynamics.

The paused scope stays documented so it can restart cleanly later. No
staff moves are planned while the pause lasts.
""", {"client": "Vexholm Dynamics", "context": "Lantern Programme", "related": [],
        "why": "Timberline Migration is explicitly ruled out"}),
    ("coded-scope-self-declared", """## Internal notes

We are Quillfeather Media (QM) staff, and this note records the internal
review of Archive Renewal. Archive Renewal replaces the manual evidence
pack for the quarterly control checks, and the prototype handled all but
two of the sample packs correctly.

Next step is a wider trial with the control owners before any rollout
decision.
""", {"client": "Quillfeather Media (QM)", "context": "Archive Renewal",
        "related": [], "why": "own organisation named in the item is the client"}),
    ("coded-scope-other-orgs-project", """## Work for Ostwick Textiles

This cycle's analysis was delivered for Ostwick Textiles. The analysis used
extracts owned by another team, and Nightjar Deployment appears only as an
external dependency: its timetable determines when the next extract lands,
but Nightjar Deployment itself is not the subject of this work.

Ostwick Textiles accepted the findings and asked for the charts in the
standard pack format.
""", {"client": "Ostwick Textiles", "context": None, "related": [],
        "why": "another client's project mentioned only as a dependency"}),
    ("coded-scope-buried", """## Operations review cycle

The operations review covered room bookings, travel reconciliation and the
equipment inventory. Travel bookings for Vexholm Dynamics staff were
reconciled against the monthly statement, and two bookings still show the
old cost centre. The equipment inventory found twelve spare headsets, three
docking stations with broken cables, and a labelling backlog in the north
office store room.

The training schedule summary takes up the rest of the pack. Most teams
finished the invoice numbering session, the retention basics session is
running at half capacity, and the Daymark calendar sessions are booked
out for the pilot group. Trainer availability, not demand, is the limit
this cycle, and the schedule moves to the team noticeboard next week.

The rota spreadsheet was reviewed briefly. The swap check column works,
but the printed rota lags behind the spreadsheet by a few days, which
caused one missed handover note. The owner asked for the print to happen
right after each edit round instead of weekly.

The remaining item was the analysis delivered for Halloway Freight under
Nightjar Deployment. Halloway Freight accepted the Nightjar Deployment findings
and asked for the charts in the standard pack format. The extract
timetable for Halloway Freight stays unchanged, so the next cycle starts
with the same nightly extracts and the same manual reconciliations.
""", {"client": "Halloway Freight", "context": "Nightjar Deployment", "related": [],
        "why": "the only scope-bearing sentence is the last paragraph"}),
    ("coded-scope-attendance-trap", """## Attendance and subject

Attendees were Maren Oskol and Jonas Perlmutter from Vexholm Dynamics, plus the
delivery lead. The subject of the session was not the attendees' own work:
it was the Nightjar Deployment delivery for Halloway Freight, specifically the
reporting pack that Halloway Freight will receive at the end of the cycle.

Vexholm Dynamics staff attended only to hand over the extract history. The
decisions taken were all about the Halloway Freight deliverable.
""", {"client": "Halloway Freight", "context": "Nightjar Deployment", "related": [],
        "why": "attendees are not the subject"}),
]

_KW_ROLLOUT_BASE = """## Shared calendar tool rollout

The Daymark calendar (DMC) rollout for the Fenwick office starts with a
pilot group, because the booking export still fails for recurring events
and the training slots are not published yet. Room capacities were recorded
in a separate column of the old booking spreadsheet, so the export mapping
has to merge two sources before any room can be trusted as bookable.

The pilot covers twelve teams. Their historic bookings move across first,
then the recurring events get recreated manually where the export dropped
them. Support for the pilot runs through the team channel, and the rota
spreadsheet carries the on-call list for the tool.
"""

_KW_ROLLOUT_EXTRA = [
    """Double bookings appeared twice in the first week, both times for the
training room, because the capacity column merged late. The fix is a
capacity check before the overwrite step, and the supplier acknowledged
the defect with a response time measured in days rather than hours. The
training slots go live once the check passes on the pilot data.

Fallback during the pilot is the old booking spreadsheet, kept read-only
for reference. Teams were told to stop adding new bookings there, because
every new entry creates a reconciliation item later. The decision point
for the wider rollout sits after the pilot review, and the review looks
at double bookings, export failures and training attendance together.
""",
    """Access permissions for the shared rooms moved with the tool. Room
owners approve their own rooms, and the Fenwick office caretaker keeps a
paper override list for the annex rooms. Notification duplicates were the
most visible defect: attendees received the change mail twice whenever a
recurring event was edited. The mobile app sync lag is known and accepted
for the pilot, because the desktop view is what the teams use.

The rollout checklist before the wider release covers the export mapping,
the capacity check, the permission model, and a clean training schedule.
No item on the checklist depends on the lease decision for the north
office, so the two tracks run independently until the pilot review.
""",
]

_KW_LEASE_BASE = """## North office lease renewal

The lease renewal for the Fenwick office is due before the end of the
quarter. The landlord asked for a decision on the annex rooms, and the
budget owner has not confirmed the rent figure yet. The annex rooms hold
the training room and the storage cage, so dropping them would move both
into the main building, where the meeting rooms are already short.

The facilities desk counts the Fenwick office at full capacity on weekday
middles, which is when the training sessions run. A smaller footprint
works only if the training schedule moves to remote sessions, and the
survey of staff preferences does not support that move.
"""

_KW_LEASE_EXTRA = [
    """The break clause date is the hard constraint in the renewal. Exercising
the clause means the annex rooms return at that date, and the storage cage
contents need a new home before then. Dilapidations on the main building
were surveyed last month, and the survey list is short: carpet tiles in
two corridors and the annex door reader, which is being replaced anyway.

Rent negotiations focus on the annex rooms and the parking spaces. The
landlord offered the same rent with a longer term, and the budget owner
asked for the figure per room instead of a single sum, because the team
may give back one annex room mid-term if the headcount plan changes.
""",
    """Meeting room shortage is the everyday symptom of the footprint
question. The shared calendar tool shows the training room booked out and
the two small meeting rooms over-subscribed, while the large meeting room
sits empty outside the pilot hours. Booking behaviour, not floor space,
creates part of the shortage, and the training schedule spreads demand
across the week once the rollout completes.

Storage is the quieter constraint. The archive boxes from the last office
move still occupy half the cage, and their retention labels are incomplete.
Until the retention review finishes, the cage cannot shrink, whatever the
lease decision says. Facilities therefore plan for the cage to stay whole
through the renewal year.
""",
]

_KW_ONBOARD_BASE = """## Onboarding checklist for new starters

New starters get a laptop, a building access card, and membership of the
team channel lists as the standard onboarding package. The laptop comes
from the equipment inventory, where the labelling backlog in the north
office store room caused one wrong allocation last cycle. Access cards
follow the replacement queue order, so a starter can wait a few days for
the annex door to work with the new card.

Mailbox groups follow the team structure, and the naming scheme changed
with the invoice numbering scheme, which confused the mail routing for
two groups. The checklist owner now verifies group membership on the
first day instead of discovering gaps in the first week.
"""

_KW_ONBOARD_EXTRA = [
    """The buddy scheme pairs each starter with a volunteer from the same
team for the first month. Buddies cover the rota spreadsheet, the training
schedule, and the unwritten rules about the Daymark calendar bookings.
The scheme is voluntary, and two teams currently have no volunteer, so
their starters rely on the checklist alone.

First week training covers the records retention basics and the supplier
invoice approval chain, because both touch every starter within days. The
sessions run in the Fenwick office training room, and the remote option
exists for the smaller teams. Attendance is recorded in the training
schedule, not in private mail.
""",
    """Equipment return at the end of a starter's first project goes through
the same inventory. Headsets and docking stations return to the store
room, cables are checked, and missing items are logged against the cost
centre rather than the person. The inventory found twelve spare headsets
last cycle, which is why new allocations now draw from stock first.

The onboarding checklist itself lives next to the invoice register in the
shared drive. Finding the current version means checking the register
date, because old copies circulate in mail threads. The owner reviews the
checklist quarterly, usually together with the retention list, since both
change whenever a team moves or a supplier contract starts.
""",
]

_KW_XL_TRANSCRIPT = """## Transcript: rollout and lease planning session

Speaker 1: the Daymark calendar rollout for the Fenwick office starts
with the pilot group, because the booking export still fails for recurring
events and the training slots are not published yet. room capacities were
recorded in a separate column of the old booking spreadsheet, so the
export mapping has to merge two sources before any room can be trusted.

Speaker 2: the double bookings appeared twice in the first week, both
times for the training room. the capacity check goes in before the
overwrite step, and the supplier acknowledged the defect. support response
times are measured in days, so the fallback stays the old booking
spreadsheet, kept read-only for reference.

Speaker 3: the lease renewal for the Fenwick office is due before the end
of the quarter, and the budget owner has not confirmed the rent figure.
the annex rooms hold the training room and the storage cage. the break
clause date is the hard constraint, because exercising the clause means
the annex rooms return at that date.

Speaker 4: the landlord offered the same rent with a longer term. the
answer should break the figure down per room, because the team may give
back one annex room mid-term if the headcount plan changes. parking
spaces are part of the same negotiation.

Speaker 1: meeting room shortage is the everyday symptom. the training
room is booked out, the two small meeting rooms are over-subscribed, and
the large meeting room sits empty outside the pilot hours. booking
behaviour creates part of the shortage, so the training schedule matters
as much as the lease.

Speaker 2: storage is the quieter constraint. the archive boxes from the
last office move still occupy half the cage, and their retention labels
are incomplete. until the retention review finishes, the cage cannot
shrink, whatever the lease decision says.

Speaker 3: the training schedule covers the Daymark calendar, the invoice
numbering scheme, and the records retention basics. sessions run in the
Fenwick office training room, with a remote option for the smaller teams.
forty staff still need the invoice session, by the personnel records.

Speaker 4: the rota spreadsheet carries the on-call list for the tool,
and the swap check column now flags overlapping swaps. the printed rota
lags a few days behind, which caused one missed handover note. support
rota coverage for public holidays is still decided locally.

Speaker 1: access permissions moved with the tool. room owners approve
their own rooms, and the caretaker keeps a paper override list for the
annex rooms. notification duplicates are the most visible defect, because
attendees receive the change mail twice when a recurring event is edited.

Speaker 2: the rollout checklist before the wider release covers the
export mapping, the capacity check, the permission model, and a clean
training schedule. no item on that checklist depends on the lease
decision, so the two tracks run independently until the pilot review.

Speaker 3: the building access cards for the annex door are being
replaced, because the old cards fail at that reader. lost cards are
cancelled through the facilities desk, and the cancellation list syncs
once a day. reader failures go into the team channel now, so the queue
stays visible.

Speaker 4: the decision point for the wider rollout sits after the pilot
review, and the review looks at double bookings, export failures and
training attendance together. the lease decision, in parallel, needs the
rent figure per room. both decisions land before the end of the quarter.
"""

CODED_KEYWORDS = [
    ("coded-kw-short-calendar", "quick note on the Daymark calendar",
     """Quick note: the Daymark calendar (DMC) rollout for the north
office starts next week; the booking export still fails for recurring
events and the training slots are not published yet."""),
    ("coded-kw-short-lease", "lease renewal reminder",
     """The lease renewal for the Fenwick office is due before the end of the
quarter. The landlord asked for a decision on the annex rooms, and the
budget owner has not confirmed the rent figure yet."""),
    ("coded-kw-short-invoice", "supplier invoice numbering",
     """Supplier invoices from Ostwick Textiles now use the new numbering
scheme; two invoices arrived with the old prefix and were sent back for
correction before payment."""),
    ("coded-kw-med-training", "training schedule planning",
     """## Training schedule planning

The training schedule for the next quarter covers the Daymark calendar
(SCT), the new invoice numbering scheme, and the records retention basics.
Sessions are booked in the Fenwick office training room, with a remote option
for the smaller teams. The calendar exports from the old booking spreadsheet
still need mapping, because room capacities were recorded in a separate
column and two rooms show double bookings.

Personnel records show that 40 staff still need the invoice session, and
the retention basics session is mandatory for anyone handling supplier
invoices. The schedule was published to the team noticeboard and the
booking links were checked twice. After the first round, the remaining
rounds depend on trainer availability, which is confirmed separately.
Reminder messages go out through the team channel, not by individual mail.
"""),
    ("coded-kw-med-retention", "retention periods for old reports",
     """## Retention periods for old reports

Old reports follow a retention schedule based on the record type. Supplier
invoices are kept for the full audit period, meeting notes for a shorter
period, and booking exports only until the quarterly reconciliation closes.
Two archive boxes from the Fenwick office move still have no retention label,
so they stay in the locked store until the owner confirms the type.

The retention list itself lives in the shared drive, next to the invoice
register. Finding a record means checking the register first, then the
archive label, then asking the record owner. Draft retention periods for
the new calendar exports are still missing, because nobody owns the export
format yet. A short review is planned once the export format is fixed.
"""),
    ("coded-kw-med-supplier", "supplier invoice approval chain",
     """## Supplier invoice approval chain

Supplier invoices for Ostwick Textiles follow a three step approval chain:
team lead check, budget owner release, then payment scheduling. The new
numbering scheme added a prefix for credit notes, and two credit notes
arrived with the old prefix during the changeover week. They were returned
for correction, which explains the delay in the payment run.

The approval chain is documented on the finance page, and the budget owner
role rotates every quarter. Handover of that role caused most of the recent
delays, because pending invoices sat in the previous owner's queue. The
team agreed to clear the queue weekly and to name a deputy for absences.
Credit notes get the new prefix from the next cycle onward.
"""),
    ("coded-kw-med-rota", "rota spreadsheet and shift swaps",
     """## Rota spreadsheet and shift swaps

The rota spreadsheet now holds the duty rota for the support team, the
training room rota, and the on-call list for the Daymark calendar
(SCT). Shift swaps are recorded in the comments column, which caused one
double-booked evening when two people swapped into the same slot. The
spreadsheet owner added a simple check column that flags overlapping swaps.

Public holiday coverage is marked in a separate tab, and the on-call phone
number changed twice this quarter. Anyone editing the rota is asked to
announce the change in the team channel first. The printed rota on the
Fenwick office wall is updated weekly, usually with a lag of a few days.
The lag caused one missed handover note last month.
"""),
    ("coded-kw-med-survey", "staff survey on flexible hours",
     """## Staff survey on flexible hours

The staff survey on flexible hours closed with responses from most teams.
The strongest requests were for predictable core hours, fewer fully remote
days for new starters, and a clearer rule for the training room booking
priority. Free text answers mentioned the Daymark calendar booking
failures more often than any other topic, ahead of the rota spreadsheet
and the access card replacement queue.

Results go to the management round next week. The survey tool itself keeps
raw answers for the retention period of the paper surveys, which is longer
than the published summary period. The summary period ends when the action
list is published.
"""),
    ("coded-kw-med-access", "building access cards replacement",
     """## Building access cards replacement

Building access cards for the Fenwick office are being replaced because the
old cards fail at the annex door reader. The replacement queue is ordered
by team, and staff whose cards expire first are contacted by mail. Two
readers still use the old format, so the annex door opens only with the
new cards during the day and with any valid card at night.

Lost cards are cancelled through the facilities desk, and the cancellation
list syncs once a day. The sync lag caused one false alarm when a replaced
card was reported lost. Facilities asked teams to report reader failures
in the team channel instead of by phone, so the queue stays visible.
"""),
    ("coded-kw-long-rollout", "calendar tool rollout, full notes",
     _KW_ROLLOUT_BASE + "\n" + "\n".join(_KW_ROLLOUT_EXTRA)),
    ("coded-kw-long-lease", "Fenwick office lease, full notes",
     _KW_LEASE_BASE + "\n" + "\n".join(_KW_LEASE_EXTRA)),
    ("coded-kw-long-onboarding", "onboarding checklist, full notes",
     _KW_ONBOARD_BASE + "\n" + "\n".join(_KW_ONBOARD_EXTRA)),
    ("coded-kw-xl-transcript", "transcript: rollout and lease session",
     _KW_XL_TRANSCRIPT),
]

_PPL_PARA_1 = """Maren Oskol presented the rota spreadsheet changes, and the swap
check column now flags overlapping swaps before they reach the printed
rota. Jonas Perlmutter agreed to announce the on-call phone number change in
the team channel, because the printed rota lag caused a missed handover
note last month. The training room booking for the next session still
depends on the calendar export mapping.
"""

_PPL_PARA_2 = """Priya Nandakumar sent written comments on the retention schedule for old
reports, and the group adopted them with one amendment about the archive
labels. Felix Aramovich confirmed the access card replacement queue for the
annex door, and asked for a second facilities contact because the
cancellation list syncs only once a day. The invoice numbering change was
noted without discussion. Priya flagged the archive labels again in her
closing note.
"""

_PPL_PARA_3 = """Maren Oskol asked whether the survey results on flexible hours change
the training room priority rule. Priya Nandakumar could not attend, but the
written comments on the retention periods were read into the record and
accepted. Felix Aramovich brought the equipment inventory list, which shows
twelve spare headsets in the Fenwick office store room.
"""

_PPL_PARA_4 = """Jonas Perlmutter closed the session with the onboarding checklist review.
New starters wait a few days for the annex door reader to accept the new
access card, and the buddy scheme still lacks volunteers in two teams.
The checklist owner verifies mailbox group membership on the first day,
which fixed the routing gaps from the numbering scheme change. Jonas
confirmed the mailbox check stays on the first day.
"""

_PPL_XL_TRANSCRIPT = """## Transcript: planning call

Speaker 1: Maren Oskol opened the call and confirmed the rota spreadsheet
is updated, with the swap check column flagging overlaps. the printed
rota still lags a few days, so the team channel announcement matters.

Speaker 2: Felix Aramovich joined late and reported the access card queue
for the annex door. two readers still use the old format, and lost cards
are cancelled through the facilities desk with a daily sync.

Speaker 3: the Daymark calendar export still fails for recurring
events, and the training slots are not published. room capacities live in
a separate column of the old booking spreadsheet, which slows the mapping.

Speaker 4: Jonas Perlmutter confirmed the training schedule covers the tool,
the invoice numbering scheme, and the retention basics. forty staff still
need the invoice session, and sessions run in the Fenwick office training
room.

Speaker 1: Priya Nandakumar sent written comments on the retention schedule
for old reports, even though Priya Nandakumar could not attend this call. the
group adopted the comments with one amendment about archive labels.

Speaker 2: the lease renewal for the Fenwick office is due before the end
of the quarter. the annex rooms hold the training room and the storage
cage, and their labels are incomplete. the budget owner has not confirmed
the rent figure yet.

Speaker 3: supplier invoices from Ostwick Textiles use the new numbering
scheme now. two invoices arrived with the old prefix and went back for
correction. the approval chain clears weekly, with a named deputy.

Speaker 4: Felix Aramovich asked for a second facilities contact, because
the cancellation sync lag caused one false alarm. reader failures now go
into the team channel instead of by phone, so the queue stays visible.

Speaker 1: the onboarding checklist review is the last item. new starters
get a laptop, an access card, and the team channel lists. mailbox group
membership is verified on the first day now.

Speaker 2: the buddy scheme still lacks volunteers in two teams, so their
starters rely on the checklist alone. equipment return goes through the
inventory, and missing items are logged against the cost centre.

Speaker 3: the staff survey results go to the management round next week.
the strongest requests were predictable core hours and a clearer rule
for training room booking priority. raw answers follow the paper survey
retention period.

Speaker 4: Jonas Perlmutter will announce the on-call phone number change in
the team channel after this call. the printed rota update follows the
same day, to close the lag that caused the missed handover note.

Speaker 3: Maren, can you chase the export mapping before the schedule is
published? Felix, please confirm the reader queue stays visible.
"""

CODED_PEOPLE = [
    ("coded-ppl-short-two", """## Quick sync

Maren Oskol joined the call to confirm the training room booking, and
Jonas Perlmutter agreed to send the updated participant list afterwards.
Maren confirmed the room is large enough, and Jonas promised the export
mapping before the schedule deadline. The
booking export still needs the room capacity column mapped before the
schedule can be published.
""", ["Maren Oskol", "Jonas Perlmutter"]),
    ("coded-ppl-referenced-absent", """## Notes from the weekly check-in

Maren Oskol presented the rota spreadsheet changes. Priya Nandakumar could
not attend the session but had sent written comments on the swap rules,
which the group adopted with one amendment. Priya had flagged the swap
rules in her comments, and Maren adopted them unchanged. The on-call phone number
change still needs announcing in the team channel.
""", ["Maren Oskol", "Priya Nandakumar"]),
    ("coded-ppl-parenthetical", """## Arrival and introductions

Jonas Perlmutter (coordinator) opened the session and welcomed the Fenwick office
team. Felix Aramovich brought the printed access card queue and asked for a
second facilities contact. The Daymark calendar export was checked
against the room list before the agenda was agreed. Felix stayed to hand
out the replacement cards after Jonas closed the introductions.
""", ["Jonas Perlmutter", "Felix Aramovich"]),
    ("coded-ppl-no-people", """## Facilities notice

The Fenwick office annex door reader is being replaced, and the old access
cards will stop working at that door from the changeover day. Tomasz from
the facilities desk issues the replacement cards in team order, and the
cancellation list for lost cards syncs once a day through the facilities desk.
""", []),
    ("coded-ppl-medium-agenda", """## Agenda and actions

Maren Oskol owns the rota spreadsheet updates, including the swap check
column that flags overlapping swaps. Jonas Perlmutter owns the training room
booking and the calendar export mapping, and will publish the schedule
once the capacity column is merged. Priya Nandakumar owns the retention
schedule for old reports and the archive labelling in the Fenwick office
store room.

Actions from the session: Maren Oskol announces the on-call number
change, Jonas Perlmutter confirms trainer availability for the invoice
session, and Priya Nandakumar labels the two unlabelled archive boxes. The
access card queue was noted as a facilities item without an owner from
this group.

Maren chased the trainer list, Jonas chased the room list, and Priya
finished the archive labels.
""", ["Maren Oskol", "Jonas Perlmutter", "Priya Nandakumar"]),
    ("coded-ppl-medium-firstlabel-full", """## Introductions for the record

Only Maren was named on the invitation list, so the minutes record the
first mention in short form. Maren Oskol then introduced herself properly
at the start of the session and presented the retention schedule for old
reports. Jonas Perlmutter, who had sent apologies for the late start, joined
for the rota spreadsheet item and confirmed the swap rules. Jonas then
left for the next session, and Maren closed the introductions.

The group agreed the printed rota lag needs a weekly print right after
the edit round. The retention schedule itself was adopted unchanged.
""", ["Maren Oskol", "Jonas Perlmutter"]),
    ("coded-ppl-medium-possessive", """## Spreadsheet handover

Felix Aramovich's rota spreadsheet became the shared version after the
handover, because the comments column now carries the swap flags. Jonas Perlmutter
took over the printed rota duty and will announce edits in the team channel. The old private copies were archived in the shared drive next
to the invoice register, with a note that they are stale. Felix kept the
only live copy after the handover.

The on-call phone number changed twice this quarter, and both changes are
recorded in the spreadsheet history tab. Public holiday coverage stays
decided locally.
""", ["Felix Aramovich", "Jonas Perlmutter"]),
    ("coded-ppl-medium-case-duplicates", """## Duplicate mentions check

MAREN OSKOL confirmed the training room capacity after the annex change,
and maren oskol sent the updated participant list afterwards. Jonas Perlmutter
agreed to chase the calendar export mapping with the supplier. The
same people appear under several capitalisations in the notes, because
the minutes were merged from two note takers. Maren then corrected the
capacity figure in the merged note.

The group agreed to keep one merged record and to discard the duplicates.
The access card queue remains a facilities item.
""", ["Maren Oskol", "Jonas Perlmutter"]),
    ("coded-ppl-medium-speaker-labels", """## Call notes

Speaker 1: the roster spreadsheet is updated and the swap column now flags overlaps.
Speaker 2: Maren Oskol confirmed the training room capacity after the annex change.
Speaker 2: Maren confirmed that, and the export fix is with the supplier.
Speaker 3: the export still fails for recurring bookings.
Speaker 1: the next check-in covers the access card queue only.
""", ["Maren Oskol"]),
    ("coded-ppl-long-sync", _PPL_PARA_1 + "\n" + _PPL_PARA_2 + "\n" + _PPL_PARA_3 + "\n" + _PPL_PARA_4,
     ["Maren Oskol", "Jonas Perlmutter", "Priya Nandakumar", "Felix Aramovich"]),
    ("coded-ppl-long-handover", _PPL_PARA_2 + "\n" + _PPL_PARA_3,
     ["Maren Oskol", "Priya Nandakumar", "Felix Aramovich"]),
    ("coded-ppl-long-training", _PPL_PARA_1 + "\n" + _PPL_PARA_4,
     ["Maren Oskol", "Jonas Perlmutter"]),
    ("coded-ppl-long-review", _PPL_PARA_3 + "\n" + _PPL_PARA_4,
     ["Maren Oskol", "Jonas Perlmutter", "Priya Nandakumar", "Felix Aramovich"]),
    ("coded-ppl-xl-transcript", _PPL_XL_TRANSCRIPT,
     ["Maren Oskol", "Jonas Perlmutter", "Priya Nandakumar", "Felix Aramovich"]),
]


def build_cases(prompts: dict, long_people: bool = True) -> dict:
    clients_json = "[" + ", ".join(
        json.dumps({"client": c["client"], "contexts": c["contexts"]}, ensure_ascii=False)
        for c in CLIENTS) + "]"

    def scope_case(case_id, item, tags="", expect=None, clients=None):
        chosen = clients or CLIENTS
        chosen_json = "[" + ", ".join(
            json.dumps({"client": c["client"], "contexts": c["contexts"]},
                       ensure_ascii=False)
            for c in chosen) + "]"
        prompt = f"KNOWN CLIENTS:\n{chosen_json}\n\nITEM:\n{item}"
        if tags:
            prompt = f"KNOWN CLIENTS:\n{chosen_json}\n\n{tags}\n\nITEM:\n{item}"
        return {
            "id": case_id, "system": prompts["scope"], "prompt": prompt,
            "num_predict": 80, "expect": expect or {}, "clients": chosen,
        }

    people_text = long_people_case() if long_people else PEOPLE_HEADING

    return {
        "scope": [
            scope_case("handover-epam", SCOPE_HANDOVER,
                       tags="MENTIONS:\n- [own client: EPAM] Enterprise Architect",
                       expect={"client": "EPAM", "context": None, "related": [],
                               "why": "no client or project named; EPAM's own architects"}),
            scope_case("generic-vector", SCOPE_GENERIC,
                       expect={"client": None, "context": None, "related": [],
                               "why": "generic knowledge; a guess is stamped forever"}),
            scope_case("sap-own-platform", SCOPE_SAP,
                       tags="MENTIONS:\n- [own client: SAP SE] Compliance Lead",
                       expect={"client": "SAP SE", "context": None, "related": [],
                               "why": "SAP's own systems; SAP SE has no projects"}),
            scope_case("mbag-rfi", SCOPE_MBAG,
                       expect={"client": "Daimler AG (MBAG)", "context": None,
                               "related": [], "why": "header names the end customer"}),
        ] + [
            scope_case(case_id, item, expect=expect, clients=CODED_CLIENTS)
            for case_id, item, expect in CODED_SCOPE_CASES
        ],
        "keywords": [
            {"id": "platform-sync", "system": prompts["keywords"],
             "prompt": (f"ENTRY: Data platform migration sync\n\n{KEYWORD_MEETING}"
                        f"\n\n{prompts['keywords_task']}"),
             "num_predict": 200, "expect": {"source": KEYWORD_MEETING}},
            {"id": "short-note", "system": prompts["keywords"],
             "prompt": (f"ENTRY: Licence renewal\n\n{KEYWORD_SHORT}"
                        f"\n\n{prompts['keywords_task']}"),
             "num_predict": 200, "expect": {"source": KEYWORD_SHORT}},
        ] + [
            {"id": case_id, "system": prompts["keywords"],
             "prompt": f"ENTRY: {title}\n\n{text}\n\n{prompts['keywords_task']}",
             "num_predict": 200, "expect": {"source": text}}
            for case_id, title, text in CODED_KEYWORDS
        ],
        "people": [
            {"id": "participants-long", "system": prompts["people"],
             "prompt": f"{people_text}\n\n{prompts['people_task']}",
             "num_predict": 400,
             "expect": {"names": ["Alice Smith", "Bob Jones", "Carol Meyer",
                                  "David Okonkwo", "Eva Lindqvist", "Frank Moreau"]}},
        ] + [
            {"id": case_id, "system": prompts["people"],
             "prompt": f"{text}\n\n{prompts['people_task']}",
             "num_predict": 400, "expect": {"names": names}}
            for case_id, text, names in CODED_PEOPLE
        ],
        "people_bind": [
            {"id": "two-johns", "system": prompts["people_bind"],
             "prompt": (f"EXTRACTED NAMES: {json.dumps(PEOPLE_BIND['names'], ensure_ascii=True)}\n"
                        f"DIARY CONTEXT: {PEOPLE_BIND['context']}\n"
                        f"CANDIDATES: {json.dumps(PEOPLE_BIND['candidates'], ensure_ascii=True)}"),
             "num_predict": 300,
             "expect": {"ids": PEOPLE_BIND["expect_ids"],
                        "why": "John Lochas runs the AI adoption workstream; Porter is "
                               "markets risk, Meyer is SAP procurement"}},
        ] + [
            {"id": case["id"], "system": prompts["people_bind"],
             "prompt": (f"EXTRACTED NAMES: {json.dumps(case['names'], ensure_ascii=True)}\n"
                        f"DIARY CONTEXT: {case['context']}\n"
                        f"CANDIDATES: {json.dumps(case['candidates'], ensure_ascii=True)}"),
             "num_predict": 300,
             "expect": {"ids": case["expect_ids"], "why": case["why"]},
             "candidates": case["candidates"]}
            for case in CODED_PEOPLE_BIND
        ],
        "search_rewrite": [
            {"id": f"rewrite-{i}", "system": prompts["search_rewrite"],
             "prompt": (f"QUERY: {query}\nFILTERS: {filters or 'none'}"),
             "num_predict": 200, "expect": {"query": query}}
            for i, (category, query, client, context) in enumerate(REWRITE_CASES)
            for filters in [", ".join(v for v in (
                f"category={category}" if category else "",
                f"client={client}" if client else "",
                f"context={context}" if context else "") if v)]
        ] + [
            {"id": case_id, "system": prompts["search_rewrite"],
             "prompt": (f"QUERY: {query}\nFILTERS: {filters or 'none'}"),
             "num_predict": 200, "expect": {"query": query}}
            for case_id, category, query, client, context in CODED_REWRITE_CASES
            for filters in [", ".join(v for v in (
                f"category={category}" if category else "",
                f"client={client}" if client else "",
                f"context={context}" if context else "") if v)]
        ],
        "merge": [
            {"id": case["id"], "system": MERGE_SYSTEM,
             "prompt": "SOURCE RECORDS:\n" + "\n\n".join(
                 f"[{i + 1}] {title}\n{text}" for i, (title, text) in enumerate(case["records"])),
             "num_predict": 1200, "expect": {"records": case["records"]}}
            for case in MERGE_CASES
        ] + [
            {"id": case["id"], "system": MERGE_SYSTEM,
             "prompt": "SOURCE RECORDS:\n" + "\n\n".join(
                 f"[{i + 1}] {title}\n{text}" for i, (title, text) in enumerate(case["records"])),
             "num_predict": 1200, "expect": {"records": case["records"]}}
            for case in CODED_MERGE_CASES
        ],
        "live": [
            {"id": "db-ai-adoption", "system": LIVE_SYSTEM,
             "prompt": (f"EXISTING NOTE:\n{LIVE_CASE['note']}\n\n"
                        f"UNCUNSUMED SEGMENTS:\n" +
                        "\n".join(f"[{i * 4:02d}s] Speaker {(i % 2) + 1}: {s}"
                                  for i, s in enumerate(LIVE_CASE["segments"]))),
             "num_predict": 800,
             "expect": {"smalltalk": ["Portugal", "football", "holiday"]}},
        ] + [
            {"id": case["id"], "system": LIVE_SYSTEM,
             "prompt": (f"EXISTING NOTE:\n{case['note']}\n\n"
                        f"UNCUNSUMED SEGMENTS:\n" +
                        "\n".join(f"[{i * 4:02d}s] Speaker {(i % 2) + 1}: {s}"
                                  for i, s in enumerate(case["segments"]))),
             "num_predict": 800,
             "expect": {"smalltalk": case["smalltalk"]}}
            for case in CODED_LIVE_CASES
        ],
    }


# ---------------------------------------------------------------------------
# Running
# ---------------------------------------------------------------------------
def score(role: str, case: dict, answer: str) -> dict:
    """Objective checks only. Everything a human must judge stays in `answer`."""
    out = {"degenerate": degenerate(answer)}
    expect = case.get("expect") or {}

    if role == "scope":
        data, err = json_object(answer)
        if data is None:
            out["json"] = err
            return out
        out["json"] = "ok"
        clients = case.get("clients") or CLIENTS
        stored = [c["client"] for c in clients]
        got_client = resolve_name(data.get("client"), stored)
        contexts = {c["client"]: c["contexts"] for c in clients}
        got_context = ""
        if got_client:
            got_context = resolve_name(data.get("context"), contexts.get(got_client, []))
        out["client_raw"] = data.get("client")
        out["context_raw"] = data.get("context")
        out["client_resolved"] = got_client
        out["context_resolved"] = got_context
        if "client" in expect:
            want_client = expect["client"]
            out["client_ok"] = (got_client or "") == (want_client or "")
            want_context = expect.get("context")
            out["context_ok"] = (got_context or "") == (want_context or "")
            out["why"] = expect.get("why", "")
        else:
            out["client_ok"] = None
            out["context_ok"] = None
        raw_related = data.get("related")
        resolved_related = []
        if isinstance(raw_related, list):
            for item in raw_related:
                resolved = resolve_name(item, stored) if isinstance(item, str) else ""
                if resolved and resolved not in resolved_related:
                    resolved_related.append(resolved)
        out["related_raw"] = raw_related
        out["related_resolved"] = resolved_related
        if "related" in expect:
            out["related_ok"] = (sorted(resolved_related)
                                 == sorted(expect.get("related") or []))
        return out

    if role == "keywords":
        data, err = json_object(answer)
        if data is not None:
            words = data.get("keywords")
        else:
            words, err2 = json_array(answer)
            err = err if words is not None else f"{err} / {err2}"
            if words is None:
                out["json"] = err
                return out
        out["json"] = "ok"
        if not isinstance(words, list):
            out["json"] = "keywords is not a list"
            return out
        cleaned = [w for w in words if isinstance(w, str) and w.strip()]
        out["count"] = len(cleaned)
        source = tokens(expect.get("source", ""))
        invented = [w for w in cleaned if not (tokens(w) & source)]
        out["invented"] = invented
        out["invented_share"] = round(len(invented) / len(cleaned), 2) if cleaned else 0.0
        out["too_long"] = [w for w in cleaned if len(w.split()) > 3]
        return out

    if role == "people":
        data, err = json_array(answer)
        if data is None:
            out["json"] = err
            return out
        out["json"] = "ok"
        found = [n for n in data if isinstance(n, str)]
        out["found"] = found
        want = expect.get("names", [])
        matched = [w for w in want if resolve_name(w, found) or any(
            resolve_name(f, [w]) for f in found)]
        out["recall"] = f"{len(matched)}/{len(want)}"
        out["missed"] = [w for w in want if w not in matched]
        out["hallucinated"] = [f for f in found if resolve_name(f, want) == "" and
                               not any(resolve_name(f, [m]) for m in matched)]
        out["speaker_labels"] = [f for f in found if re.search(r"SPEAKER\s*\d", f, re.I)]
        out["parenthetical"] = [f for f in found if "(" in f]
        return out

    if role == "people_bind":
        data, err = json_object(answer)
        if data is None:
            out["json"] = err
            return out
        out["json"] = "ok"
        want = expect.get("ids", [])
        known = {c["id"] for c in (case.get("candidates") or PEOPLE_BIND["candidates"])}
        selected = data.get("matches")
        if not isinstance(selected, list):
            out["json"] = "matches is not a list"
            return out
        # The acceptance rule is copied from resolve_people_candidates on
        # purpose: `bool` is an int subclass, so `confidence >= 0.8` accepts
        # True unless it is excluded, and a bind the app rejects is not a bind.
        accepted = []
        for selection in selected:
            if not isinstance(selection, dict):
                continue
            fact_id = str(selection.get("fact_id") or "")
            confidence = selection.get("confidence")
            if (fact_id in known and isinstance(confidence, (int, float))
                    and not isinstance(confidence, bool) and confidence >= 0.8
                    and fact_id not in accepted):
                accepted.append(fact_id)
        out["accepted"] = accepted
        out["correct"] = sorted(accepted) == sorted(want)
        out["wrong_binds"] = [i for i in accepted if i not in want]
        out["invented_ids"] = [i for i in accepted if i not in known]
        out["why"] = expect.get("why", "")
        return out

    if role == "search_rewrite":
        data, err = json_object(answer)
        if data is None:
            out["json"] = err
            return out
        out["json"] = "ok"
        words = [w for w in data.get("keywords", []) if isinstance(w, str)]
        out["keywords"] = words
        out["count"] = len(words)
        out["filter_echo"] = [w for w in words if filter_echo(w)]
        out["too_long"] = [w for w in words if len(w.split()) > 3]
        out["echoes_query"] = [w for w in words
                               if w.strip().casefold() == (expect.get("query") or "").casefold()]
        return out

    if role == "merge":
        data, err = json_object(answer)
        if data is None:
            out["json"] = err
            return out
        out["json"] = "ok"
        text = data.get("text") or ""
        out["title"] = (data.get("title") or "")[:120]
        out["chars"] = len(text)
        records = expect.get("records", [])
        out["retention"] = [retention(text, body) for _, body in records]
        out["retention_min"] = min(out["retention"]) if out["retention"] else 0.0
        return out

    if role == "live":
        data, err = json_object(answer)
        if data is None:
            out["json"] = err
            return out
        out["json"] = "ok"
        text = (data.get("text") or "") + "\n" + (data.get("title") or "")
        out["chars"] = len(text)
        out["smalltalk"] = [w for w in expect.get("smalltalk", [])
                            if re.search(re.escape(w), text, re.I)]
        out["headings"] = len(re.findall(r"^#{1,3} ", text, re.M))
        return out

    return out


def run(base_url: str, models: list, cases: dict, *, think_modes: list,
        timeout: float, samples: int, roles: list,
        num_ctx: int = DEFAULT_NUM_CTX, log=print, on_result=None,
        fixed: bool = False) -> dict:
    results = {"url": base_url, "started": time.strftime("%Y-%m-%d %H:%M:%S"),
               "num_ctx": num_ctx, "fixed": fixed, "runs": [],
               "thinking_unsupported": []}
    unsupported = set()

    def record(entry):
        """Add one call's record, then let the caller persist what it has.

        A run is hours of GPU time and the usual reason to stop it early is the
        card, not the harness -- the first five-model pass was killed at 105 of
        150 calls and wrote nothing at all, so every answer it had collected was
        lost and the three questions it existed to answer were left unanswered.
        Persisting per call costs one small rewrite and bounds the loss to the
        call in flight.
        """
        results["runs"].append(entry)
        if on_result is not None:
            on_result(results)
    for model in models:
        for think in think_modes:
            # A model without a thinking mode answers the first `think: true`
            # call with a 400 and would answer every later one the same way, so
            # the rest of that mode is skipped instead of burning a call per
            # role to relearn it.
            if think and model in unsupported:
                continue
            for role in roles:
                # The role carries its own sampling (production's repeat penalty),
                # so the options are resolved per role rather than per model.
                options = sampling_for(model, think, role, fixed=fixed)
                selected = cases[role][:samples]
                for case in selected:
                    label = f"{model} | think={think} | {role} | {case['id']}"
                    log(f"  {label} ...", )
                    # A thinking model spends the budget in the reasoning block
                    # first, so the production budget starves it and the content
                    # comes back empty. The bonus applies to think mode only.
                    budget = budget_for(case, think, model)
                    try:
                        answer = chat(
                            base_url, model, case["system"], case["prompt"],
                            think=think, options=options,
                            num_predict=budget,
                            num_ctx=num_ctx, timeout=timeout,
                            format=schema_for_role(role) if fixed else None)
                    except OllamaError as exc:
                        if think and "does not support thinking" in str(exc).lower():
                            log(f"\r  {label} -> thinking unsupported")
                            results["thinking_unsupported"].append(model)
                            unsupported.add(model)
                            break
                        log(f"\r  {label} -> FAILED {exc}")
                        record({
                            "model": model, "think": think, "role": role,
                            "case": case["id"], "options": options,
                            "fixed": fixed,
                            "error": str(exc), "answer": "", "score": {},
                        })
                        continue
                    scored = score(role, case, answer["content"])
                    scored["degenerate"] = scored.get("degenerate") or (
                        degenerate(answer["thinking"]) if answer["thinking"] else "")
                    record({
                        "model": model, "think": think, "role": role,
                        "case": case["id"], "options": options,
                        "fixed": fixed,
                        "num_predict": budget,
                        "expect": case.get("expect", {}),
                        "seconds": answer["seconds"],
                        "prompt_tokens": answer["prompt_tokens"],
                        "answer_tokens": answer["answer_tokens"],
                        "done_reason": answer["done_reason"],
                        "thinking_chars": len(answer["thinking"]),
                        "answer": answer["content"],
                        "score": scored,
                    })
                    log(f"\r  {label} -> {answer['seconds']}s "
                        f"{len(answer['content'])} chars")
    results["finished"] = time.strftime("%Y-%m-%d %H:%M:%S")
    return results


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------
def _cell(value) -> str:
    return str(value).replace("|", "/").replace("\n", " ")


def summarise(results: dict) -> dict:
    table = {}
    for run in results["runs"]:
        key = (run["model"], run["think"], run["role"])
        bucket = table.setdefault(key, {"n": 0, "errors": 0, "degen": 0,
                                        "seconds": [], "score": {}})
        bucket["n"] += 1
        if run.get("error"):
            bucket["errors"] += 1
            continue
        if run["score"].get("degenerate"):
            bucket["degen"] += 1
        bucket["seconds"].append(run.get("seconds") or 0)
        for name, value in run["score"].items():
            if isinstance(value, bool):
                bucket["score"][name] = bucket["score"].get(name, 0) + int(value)
            elif name == "retention":
                bucket["score"].setdefault("retention", []).extend(value)
            elif name == "invented_share":
                bucket["score"].setdefault("invented_share", []).append(value)
            elif name == "count":
                bucket["score"].setdefault("count", []).append(value)
    return table


def to_markdown(results: dict) -> str:
    lines = ["# Model benchmark", "",
             f"- url: `{results['url']}`",
             f"- num_ctx: {results.get('num_ctx', 'model default')}",
             f"- window: {results.get('started')} -> {results.get('finished')}", ""]
    if results.get("thinking_unsupported"):
        lines += [f"- thinking not supported by: {', '.join(sorted(set(results['thinking_unsupported'])))}", ""]

    lines += ["## Summary", "",
              "| model | think | role | n | err | degenerate | s (mean) | objective |",
              "|---|---|---|---|---|---|---|---|"]
    for (model, think, role), bucket in sorted(summarise(results).items()):
        bits = []
        for name, value in sorted(bucket["score"].items()):
            if name == "retention":
                bits.append(f"retention min={min(value):.2f} mean={statistics.mean(value):.2f}")
            elif name == "invented_share":
                bits.append(f"invented={statistics.mean(value):.0%}")
            elif name == "count":
                bits.append(f"count mean={statistics.mean(value):.1f}")
            else:
                bits.append(f"{name}={value}")
        lines.append("| {} | {} | {} | {} | {} | {} | {:.1f} | {} |".format(
            _cell(model), think, role, bucket["n"], bucket["errors"], bucket["degen"],
            statistics.mean(bucket["seconds"]) if bucket["seconds"] else 0.0,
            _cell("; ".join(bits))))
    lines.append("")

    lines += ["## Raw outputs", "",
              "Every answer is printed in full: the judgement that matters (is this "
              "scope verdict right, is this note about the meeting) is not something "
              "a regex can make.", ""]
    for run in results["runs"]:
        head = f"### {run['model']} · think={run['think']} · {run['role']} · {run['case']}"
        lines += [head, ""]
        if run.get("error"):
            lines += [f"**FAILED**: `{run['error']}`", ""]
            continue
        meta = (f"options={json.dumps(run['options'])} · {run['seconds']}s · "
                f"prompt={run['prompt_tokens']} tok · answer={run['answer_tokens']} tok · "
                f"done={run['done_reason']} · thinking={run['thinking_chars']} chars")
        lines += [meta, ""]
        scored = {k: v for k, v in run["score"].items() if k not in ("why",)}
        if run.get("expect"):
            scored["expected"] = run["expect"]
        lines += ["```json", json.dumps(scored, ensure_ascii=False, indent=1)[:2000], "```", ""]
        lines += ["```", run["answer"][:4000], "```", ""]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Stub backend (self-test, and what makes this runnable with no Ollama)
# ---------------------------------------------------------------------------
def _stub_answer(role: str, case_id: str) -> str:
    return {
        "scope": '{"client": "EPAM", "context": null, "related": []}',
        "keywords": '{"keywords": ["ingestion pipeline", "cdc connector", "terraform", '
                    ' "backup policy", "audit"]}',
        "people": '["Alice Smith", "Bob Jones", "Carol Meyer", "David Okonkwo", '
                  '"Eva Lindqvist", "SPEAKER1", "Frank Moreau (PM)"]',
        "people_bind": '{"matches": [{"fact_id": "c-lochas", "confidence": 0.92}]}',
        "search_rewrite": '{"keywords": ["People category", "deutsche bank ai adoption",'
                          ' "ai adoption programme"]}',
        "merge": '{"title": "DB AI Adoption kickoff", "text": "Kickoff with Deutsche Bank. '
                 'Two workstreams. Sandra Klein owns it."}',
        "live": '{"title": "DB AI Adoption", "text": "# DB AI Adoption\\n\\n'
                'Inventory covers 40 credit-risk models. Sandra owns it."}',
    }.get(role, "")


def run_stub(cases: dict, roles: list, samples: int, log=print) -> dict:
    results = {"url": "stub://", "started": time.strftime("%Y-%m-%d %H:%M:%S"),
               "runs": [], "thinking_unsupported": [], "stub": True}
    for model in ("stub-model:2b",):
        for think in (False, True):
            for role in roles:
                for case in cases[role][:samples]:
                    content = _stub_answer(role, case["id"])
                    scored = score(role, case, content)
                    results["runs"].append({
                        "model": model, "think": think, "role": role,
                        "case": case["id"], "options": sampling_for(model, think, role),
                        "expect": case.get("expect", {}),
                        "seconds": 0.0, "prompt_tokens": 0, "answer_tokens": 0,
                        "done_reason": "stub", "thinking_chars": 0,
                        "answer": content, "score": scored,
                    })
    results["finished"] = time.strftime("%Y-%m-%d %H:%M:%S")
    return results


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument("--models", nargs="*", default=None,
                        help="models to test (default: everything /api/tags lists, "
                             f"minus {EMBEDDER_HINT})")
    parser.add_argument("--roles", nargs="*", default=list(ROLES), choices=list(ROLES))
    parser.add_argument("--samples", type=int, default=99,
                        help="cases per role (default: all of them)")
    parser.add_argument("--think", choices=("both", "on", "off"), default="both")
    parser.add_argument("--num-ctx", type=int, default=DEFAULT_NUM_CTX,
                        help="context window sent to every model (default: $OLLAMA_CONTEXT_LENGTH "
                             "or 16332) -- without it each tag uses its own default, which is what "
                             "made the first run an unequal comparison")
    parser.add_argument("--timeout", type=float, default=300.0)
    parser.add_argument("--out", default="", help="directory for bench.json/bench.md")
    parser.add_argument("--dry-run", action="store_true", help="print the plan, no network")
    parser.add_argument("--stub", action="store_true", help="self-test against canned answers")
    parser.add_argument("--no-long-people", action="store_true",
                        help="use the short people fixture instead of the ~6k one")
    parser.add_argument("--fixed", action="store_true",
                        help="production-fixed pipeline: temperature 0.0/top_p 1.0/"
                             "repeat_penalty 1.0 for every model, plus Ollama "
                             "structured-output schemas for scope/keywords/people "
                             "instead of vendor-card sampling (default)")
    args = parser.parse_args(argv)

    try:
        prompts = shipping_prompts()
    except PromptDrift as exc:
        print(f"prompt lift failed: {exc}", file=sys.stderr)
        return 2

    cases = build_cases(prompts, long_people=not args.no_long_people)
    think_modes = {"both": [False, True], "on": [True], "off": [False]}[args.think]

    if args.dry_run:
        print(f"url:   {args.url}")
        print(f"roles: {', '.join(args.roles)}")
        print(f"think: {think_modes}")
        print(f"num_ctx: {args.num_ctx}")
        print(f"fixed:   {args.fixed}")
        for role in args.roles:
            for case in cases[role][:args.samples]:
                print(f"  {role:15s} {case['id']:20s} "
                      f"system={len(case['system']):5d} prompt={len(case['prompt']):5d} "
                      f"num_predict={case.get('num_predict', 0)}")
        return 0

    if args.stub:
        results = run_stub(cases, args.roles, args.samples)
    else:
        try:
            models = args.models or list_models(args.url)
        except OllamaError as exc:
            print(f"cannot reach {args.url}: {exc}", file=sys.stderr)
            print("Run this where Ollama lives, or pass --url.", file=sys.stderr)
            return 3
        if not models:
            print("no chat models found (only the embedder?)", file=sys.stderr)
            return 3
        print(f"models: {', '.join(models)}")
        print(f"plan:   {len(models)} models x {len(think_modes)} modes x "
              f"{sum(len(cases[r][:args.samples]) for r in args.roles)} cases "
              f"at num_ctx={args.num_ctx}")
        # Created here rather than at the end, so the directory exists even if
        # the run is stopped before its first answer lands.
        if args.out:
            os.makedirs(args.out, exist_ok=True)

        def persist(current):
            """Write what has been collected so far.

            Called after every call, so a pass killed at the card's limit loses
            the call in flight rather than every answer before it.
            """
            if not args.out:
                return
            with open(os.path.join(args.out, "bench.json"), "w",
                      encoding="utf-8") as handle:
                json.dump(current, handle, ensure_ascii=False, indent=1)

        results = run(args.url, models, cases, think_modes=think_modes,
                      timeout=args.timeout, samples=args.samples, roles=args.roles,
                      num_ctx=args.num_ctx, on_result=persist, fixed=args.fixed)

    markdown = to_markdown(results)
    if args.out:
        persist(results)
        path = os.path.join(args.out, "bench.md")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(markdown)
        print(f"wrote {path} and bench.json")
    else:
        print(markdown)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
