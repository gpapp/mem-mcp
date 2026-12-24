# LLM Review Findings Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Close the routing, schema, escalation, preset and environment findings from the 2026-12-24 LLM harness/prompts/.env review.

**Architecture:** Keep the directives in `core/common.py` as the single routing table. Call sites opt into strict schemas, irreversible routing and validation, and the live pipeline escalates one tier after its small-model validation retry. Chat exposes only the route it actually uses for tool calls. Deployment `.env` stops writing debug audio.

**Tech Stack:** Python 3.14 (stdlib unittest, AST-lifted function tests), FastAPI/async code, vanilla dashboard JS.

**Spec:** `docs/critical-config.md` (Local LLM server directives) plus the review findings recorded in this plan; no separate spec file was written.

## Global Constraints

- Never print or commit secrets from `.env`; `.env` is deployment-only.
- Server owns context window and recommended sampling: send no `num_ctx`; caller options only override for retry/decision.
- Directive tiers: tiny Granite 3.3 2B (temp 0.2, <=~2K closed-label, strict schema, validate + escalate); small Gemma 4 E2B (short/speed); large Qwen4-35B-A3B (Strata, >8K/exact/restructure/multi-turn/tool use/irreversible); validation failure/low confidence escalates one tier up.
- Tests are dotted from `mem-mcp/`: `MEM_REGISTRATION_ENABLED= /data/opt/mem-mcp/.venv/bin/python3 -m unittest tests.test_...`.
- After the change: `py_compile` changed Python, `git -c core.whitespace=cr-at-eol,-blank-at-eof diff --check`, commit, push origin main, `docker compose up -d --build mem-mcp` from repo root.

## Review Focus

- A scope classifier call that returns no JSON or an unparseable body must return `ok=False` and never stamp a permanent null.
- A model that rejects the JSON schema (HTTP 400) must still let search rewrite fall back and return heuristic/parsed variants, not crash.
- A scope-match answer outside the candidate list must be discarded even with the schema grammar.
- A live small-model timeout or `LiveNoteTooLong` must not be escalated/retried; only validation/empty failures escalate once.
- A chat request with tools must always resolve to the large route even if the client sends preset `tiny`/`small`; compact still honours the requested preset.

---

### Task 1: Route permanent scope classification through irreversible large

**Files:**
- Modify: `mem-mcp/src/mem_mcp/domain/migrate_client_context.py`
- Test: `mem-mcp/tests/test_env_wiring.py`
- Test: `mem-mcp/tests/test_matching_regressions.py`

**Interfaces:**
- Consumes: `get_llm_response(prompt, system=..., model=..., base_url=..., num_predict=80, format=SCOPE_JSON_SCHEMA, irreversible=True)` and `common.LARGE_MODEL`, `common.LARGE_LLM_URL`.
- Produces: `_classify_scope(item_text: str, clients: list) -> tuple` calls the large route with `irreversible=True`; invalid JSON still returns `(None, None, [], False)`.

- [ ] **Step 1: Write the failing tests**

In `tests/test_env_wiring.py`, replace `test_scope_classification_uses_small_model` with:

```python
def test_scope_classification_uses_irreversible_large_model(self):
    calls = self._call_sites("src/mem_mcp/domain/migrate_client_context.py")
    self.assertTrue(
        any("model=LARGE_MODEL" in c and "irreversible=True" in c
            and "format=SCOPE_JSON_SCHEMA" in c for c in calls),
        msg="permanent scope stamps must use the irreversible large route")
```

In `tests/test_matching_regressions.py`, add `LARGE_MODEL="large-stub"`, `LARGE_LLM_URL="http://large"` and `irreversible` capture to the `_classify_scope` lift namespace, and add a test in the `_ScopePromptWiring` test class asserting the stub receives `model == "large-stub"`, `base_url == "http://large"`, `irreversible is True`, `format is SCOPE_JSON_SCHEMA`. Keep a test that a responder returning `"not json"` yields `ok is False`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `MEM_REGISTRATION_ENABLED= /data/opt/mem-mcp/.venv/bin/python3 -m unittest tests.test_env_wiring.ModelRoleRoutingTests tests.test_matching_regressions.ScopePromptTests -v`
Expected: FAIL (`LARGE_MODEL` missing / `model=SMALL_MODEL` present).

- [ ] **Step 3: Implement the call-site change**

Import `LARGE_MODEL, LARGE_LLM_URL` with the existing common imports in `migrate_client_context.py`. Change the call in `_classify_scope` to:

```python
raw = await get_llm_response(
    prompt, system=_SCOPE_SYSTEM, model=LARGE_MODEL, base_url=LARGE_LLM_URL,
    num_predict=80, format=SCOPE_JSON_SCHEMA, irreversible=True)
```

Update the lift helpers in `tests/test_matching_regressions.py` to lift `SCOPE_JSON_SCHEMA` into the namespace and stub the two new constants; update any responder signature to accept `**kw`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `MEM_REGISTRATION_ENABLED= /data/opt/mem-mcp/.venv/bin/python3 -m unittest tests.test_env_wiring.ModelRoleRoutingTests tests.test_matching_regressions.ScopePromptTests -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add mem-mcp/src/mem_mcp/domain/migrate_client_context.py mem-mcp/tests/test_env_wiring.py mem-mcp/tests/test_matching_regressions.py
git commit -m "scope: route permanent classification through irreversible large model"
```

---

### Task 2: Add strict JSON schemas to search rewrite and scope match

**Files:**
- Modify: `mem-mcp/src/mem_mcp/domain/fact_manager.py`
- Modify: `mem-mcp/src/mem_mcp/domain/client_manager.py`
- Test: `mem-mcp/tests/test_matching_regressions.py`
- Test: `mem-mcp/tests/test_people_extraction.py`

**Interfaces:**
- Consumes: `SEARCH_REWRITE_JSON_SCHEMA` (object with required `keywords: array[string]`) and `SCOPE_MATCH_JSON_SCHEMA` (object with required `match: string|null`).
- Produces: `rewrite_search_query` calls `get_llm_response(..., format=SEARCH_REWRITE_JSON_SCHEMA, closed_label=True)`; `_llm_pick_scope_name` calls `get_llm_response(payload, system=_SCOPE_MATCH_SYSTEM, format=SCOPE_MATCH_JSON_SCHEMA, closed_label=True, task="classification")`.

- [ ] **Step 1: Write the failing tests**

In `tests/test_matching_regressions.py`:
- Add `"SEARCH_REWRITE_JSON_SCHEMA"` to `_REWRITE_CONSTANTS`.
- Change `_responder` in `RewriteSearchQueryCallSiteTests` to accept `format=None`, record `self.formats`, and assert in a new `test_the_rewrite_call_pins_the_keyword_schema` that `format == SEARCH_REWRITE_JSON_SCHEMA` and `self.calls` returned the parsed keywords.
- Add a test where the responder raises `RuntimeError("HTTP 400 Failed to initialize samplers")` and assert the heuristic fallback still returns `[(q, 1.0)]`.

In `tests/test_people_extraction.py`:
- Update `_lift_scope_resolver` to lift the `SCOPE_MATCH_JSON_SCHEMA` assignment alongside `_SCOPE_MATCH_SYSTEM`.
- Update `_FakeLLM.__call__` to accept `format=None, model="", **kw`, record them, and add a test in `WriteScopeResolutionTests` asserting `format is SCOPE_MATCH_JSON_SCHEMA`, `model == ""` (routing is decided by the wrapper), `closed_label is True`, `task == "classification"`.
- Keep/add a test that an answer outside `CLIENTS` is refused (`{"match": "Invented"}` -> no client match).

- [ ] **Step 2: Run tests to verify they fail**

Run: `MEM_REGISTRATION_ENABLED= /data/opt/mem-mcp/.venv/bin/python3 -m unittest tests.test_matching_regressions.RewriteSearchQueryCallSiteTests tests.test_people_extraction.WriteScopeResolutionTests -v`
Expected: FAIL (missing schema kw/constant).

- [ ] **Step 3: Implement both schemas and calls**

In `fact_manager.py`, add above `rewrite_search_query`:

```python
SEARCH_REWRITE_JSON_SCHEMA = {
    "type": "object",
    "properties": {"keywords": {"type": "array", "items": {"type": "string"}}},
    "required": ["keywords"],
    "additionalProperties": False,
}
```

Pass `format=SEARCH_REWRITE_JSON_SCHEMA, closed_label=True` on the `get_llm_response` call.

In `client_manager.py`, add above `_scope_match_payload`:

```python
SCOPE_MATCH_JSON_SCHEMA = {
    "type": "object",
    "properties": {"match": {"type": ["string", "null"]}},
    "required": ["match"],
    "additionalProperties": False,
}
```

Add `format=SCOPE_MATCH_JSON_SCHEMA, closed_label=True, task="classification"` to the `get_llm_response` call in `_llm_pick_scope_name`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `MEM_REGISTRATION_ENABLED= /data/opt/mem-mcp/.venv/bin/python3 -m unittest tests.test_matching_regressions.RewriteSearchQueryCallSiteTests tests.test_people_extraction.WriteScopeResolutionTests -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add mem-mcp/src/mem_mcp/domain/fact_manager.py mem-mcp/src/mem_mcp/domain/client_manager.py mem-mcp/tests/test_matching_regressions.py mem-mcp/tests/test_people_extraction.py
git commit -m "llm: pin JSON schemas on search rewrite and scope match"
```

---

### Task 3: Escalate live small-model validation failures one tier up

**Files:**
- Modify: `mem-mcp/src/mem_mcp/api/live_pipeline.py`
- Test: `mem-mcp/tests/test_live_notes.py` (new `LiveEscalationTests` using AST-lifted `_call_live_llm` with stub `LLMCall`/`LIVE_GATE`/sampling constants, following `_load_rewrite` in `test_matching_regressions.py`)
- Test: `mem-mcp/tests/test_env_wiring.py`

**Interfaces:**
- Consumes: `LLMCall(..., model=..., base_url=...)`, `SMALL_MODEL`, `SMALL_LLM_URL`, `LARGE_MODEL`, `LARGE_LLM_URL`, `LIVE_SAMPLING`, `LIVE_SAMPLING_RETRY`, `LiveNoteError`, `LiveNoteTooLong`.
- Produces: `_call_live_llm(...)` after the existing two attempts (small/default route) makes at most one extra `LLMCall` on `LARGE_MODEL`/`LARGE_LLM_URL` with `LIVE_SAMPLING` when the failure was an empty answer or `parse` raised `LiveNoteError`; timeout/HTTP/non-repeat exception and `LiveNoteTooLong` keep existing behavior; repeat-abort still only retried once.

- [ ] **Step 1: Write the failing tests**

In `tests/test_live_notes.py` add `LiveEscalationTests`:
- Stub `LLMCall` records `(model, base_url, num_predict, tools)` and scripts `run()` answers per call; `SMALL_MODEL="small"`, `SMALL_LLM_URL="http://small"`, `LARGE_MODEL="large"`, `LARGE_LLM_URL="http://large"`, `LIVE_SAMPLING={"temperature":0.0}`, `LIVE_SAMPLING_RETRY={"temperature":0.35}`, and `parse=json.loads`.
- Test 1: first two answers are `"not json"`, third is `'{"ok": true}'`; assert result `{"ok": True}`, three calls, third call `model == "large"` and `base_url == "http://large"`, and a warning contains `"escalating"`.
- Test 2: `parse` raises `LiveNoteTooLong` on the first answer; assert exactly one call and the exception propagates (no escalation).
- Test 3: `run()` raises `TimeoutError`; assert exactly one call and it propagates.
- Test 4: `tools`/`run_tool`/`history_seed`/`label` are preserved on the escalation call.

In `tests/test_env_wiring.py` `test_merge_uses_large_and_live_uses_small_model`, add assertions that live source contains `model=LARGE_MODEL, base_url=LARGE_LLM_URL` for the escalation route while existing small pins remain.

- [ ] **Step 2: Run tests to verify they fail**

Run: `MEM_REGISTRATION_ENABLED= /data/opt/mem-mcp/.venv/bin/python3 -m unittest tests.test_live_notes.LiveEscalationTests tests.test_env_wiring.ModelRoleRoutingTests -v`
Expected: FAIL (only two calls / no large model).

- [ ] **Step 3: Implement the escalation**

In `live_pipeline.py` `_call_live_llm`, factor the `LLMCall(...)` construction into an inner `def _make_call(call_model, call_url): return LLMCall(... model=call_model, base_url=call_url, ...)`. Keep the existing `for attempt, sampling in enumerate((LIVE_SAMPLING, LIVE_SAMPLING_RETRY))` loop over `_make_call(model or SMALL_MODEL, SMALL_LLM_URL if base_url is None else base_url)`. Track `last_error`. After the loop would raise the final `LiveNoteError` (do not catch `LiveNoteTooLong` or non-Runtime exceptions), if `label_model in (SMALL_MODEL, TINY_MODEL)` and `LARGE_MODEL` is configured and differs, log `live notes: escalating <label> validation failure to <LARGE_MODEL>` and make one call through `_make_call(LARGE_MODEL, LARGE_LLM_URL)`; run with `LIVE_SAMPLING`, parse it, and return on success; if it fails, log warning and raise the existing `LiveNoteError` naming both models. Do not escalate repeat-abort (second repeat abort still raises as before).

- [ ] **Step 4: Run tests to verify they pass**

Run: `MEM_REGISTRATION_ENABLED= /data/opt/mem-mcp/.venv/bin/python3 -m unittest tests.test_live_notes.LiveEscalationTests tests.test_env_wiring.ModelRoleRoutingTests -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add mem-mcp/src/mem_mcp/api/live_pipeline.py mem-mcp/tests/test_live_notes.py mem-mcp/tests/test_env_wiring.py
git commit -m "live: escalate small-model validation failures to large"
```

---

### Task 4: Make chat presets honest about tool-chat routing

**Files:**
- Modify: `mem-mcp/src/mem_mcp/api/chat_manager.py`
- Test: `mem-mcp/tests/test_chat.py`

**Interfaces:**
- Consumes: `resolve_preset`, `LARGE_MODEL`, `LARGE_LLM_URL`, `PRESETS`.
- Produces: `chat_models() -> list[dict]` returns only the configured large tool-chat entry (`id != "large"` entries are omitted); `run_chat_job(...)` resolves its route via `resolve_preset("large")` (regardless of requested preset, because it always supplies tools). `run_compact_job(...)` continues to use the requested preset.

- [ ] **Step 1: Write the failing tests**

In `tests/test_chat.py`:
- Replace `test_models_lists_only_configured_presets_in_order` with a test that patches all three models/URLs and asserts `chat_models() == [{"id": "large", "label": "Large - Qwen4 tool chat", "model": "large-a"}]`; also assert when `LARGE_MODEL` is empty `chat_models() == []`.
- In `JobTests`, add `test_tool_chat_always_uses_the_large_route`: patch `resolve_preset` to return `("large-model", "http://large")` for `"large"` and `("small", "http://small")` for `"small"`, run with `preset="tiny"`; assert `FakeCall` received `model == "large-model"`, `base_url == "http://large"`, and `len(tools) == 8`.
- Add `test_compact_still_honours_small_preset`: call `run_compact_job` with `preset="small"` and assert the factory received the small model/url.

- [ ] **Step 2: Run tests to verify they fail**

Run: `MEM_REGISTRATION_ENABLED= /data/opt/mem-mcp/.venv/bin/python3 -m unittest tests.test_chat.PresetTests tests.test_chat.JobTests -v`
Expected: FAIL (chat_models lists tiny/small; chat job passes preset model).

- [ ] **Step 3: Implement the route decisions**

In `chat_manager.py`:
- Change `PRESETS` labels to `("tiny", "Tiny - compact summaries")`, `("small", "Small - compact summaries")`, `("large", "Large - Qwen4 tool chat")`.
- In `run_chat_job`, replace `model, base_url = resolve_preset(preset)` with `model, base_url = resolve_preset("large")`.
- In `chat_models()`, filter to `if preset == "large" and config[preset][0] and config[preset][1]`.

`templates/chat.js` already defaults to `small` if listed else first entry, so with only `large` listed it selects `large`; no JS change required. Run `node --check templates/chat.js` in verification.

- [ ] **Step 4: Run tests to verify they pass**

Run: `MEM_REGISTRATION_ENABLED= /data/opt/mem-mcp/.venv/bin/python3 -m unittest tests.test_chat.PresetTests tests.test_chat.JobTests tests.test_chat.FrontendTests -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add mem-mcp/src/mem_mcp/api/chat_manager.py mem-mcp/tests/test_chat.py
git commit -m "chat: expose the large tool-chat route honestly"
```

---

### Task 5: Turn off debug audio capture in deployment and document the fix

**Files:**
- Modify: `.env` (deployment only, ignored; never print other values)
- Modify: `docs/critical-config.md` (short note in the live/LLM config section)
- Test: `mem-mcp/tests/test_env_wiring.py` (existing env wiring PIN; add assertion `.env.example` has `MEM_LIVE_SAVE_AUDIO=0`)

**Interfaces:**
- Consumes: `MEM_LIVE_SAVE_AUDIO` knob (compose pass-through).
- Produces: deployment `.env` has `MEM_LIVE_SAVE_AUDIO=0`; docs state the default is 0 and 1 is debug-only.

- [ ] **Step 1: Write the failing test**

In `tests/test_env_wiring.py` `EnvWiringTests`, add `test_live_save_audio_defaults_off_in_example` reading `.env.example` and asserting a line `MEM_LIVE_SAVE_AUDIO=0` exists.

- [ ] **Step 2: Run test to verify it fails**

Run: `MEM_REGISTRATION_ENABLED= /data/opt/mem-mcp/.venv/bin/python3 -m unittest tests.test_env_wiring.EnvWiringTests.test_live_save_audio_defaults_off_in_example -v`
Expected: FAIL if the example lacks the explicit value (if it already passes, keep the pin).

- [ ] **Step 3: Implement the environment and docs change**

Set `MEM_LIVE_SAVE_AUDIO=0` in `/data/opt/mem-mcp/.env` (use `sed -i 's/^MEM_LIVE_SAVE_AUDIO=.*/MEM_LIVE_SAVE_AUDIO=0/' .env`; do not cat the file). Ensure `.env.example` contains `MEM_LIVE_SAVE_AUDIO=0`. Add one sentence to `docs/critical-config.md`: `MEM_LIVE_SAVE_AUDIO=1` is a debug aid that writes every forwarded recording WAV under `logs/` and grows without bound; production leaves it 0.

- [ ] **Step 4: Verify**

Run: `grep -E '^MEM_LIVE_SAVE_AUDIO=' /data/opt/mem-mcp/.env` -> `MEM_LIVE_SAVE_AUDIO=0`.
Run: `MEM_REGISTRATION_ENABLED= /data/opt/mem-mcp/.venv/bin/python3 -m unittest tests.test_env_wiring.EnvWiringTests.test_live_save_audio_defaults_off_in_example -v` -> PASS.

- [ ] **Step 5: Commit (tracked files only; do not add `.env`)**

```bash
git add docs/critical-config.md mem-mcp/tests/test_env_wiring.py
git commit -m "docs: note live audio capture is debug-only and off by default"
```

---

### Final verification and deploy

- [ ] Run focused suites:
  `cd /data/opt/mem-mcp/mem-mcp && MEM_REGISTRATION_ENABLED= /data/opt/mem-mcp/.venv/bin/python3 -m unittest tests.test_llm_reliability tests.test_llm_harness tests.test_env_wiring tests.test_chat tests.test_matching_regressions tests.test_people_extraction tests.test_live_notes tests.test_live_transcript tests.test_prompts -v`
  Expected: all OK.
- [ ] `node --check mem-mcp/templates/chat.js`
- [ ] `py_compile` changed Python files and `git -c core.whitespace=cr-at-eol,-blank-at-eof diff --check`.
- [ ] Push (`git push origin main`) and rebuild from `/data/opt/mem-mcp`: `docker compose up -d --build mem-mcp`, then confirm `docker compose ps` shows mem-mcp Up and neo4j/qdrant healthy.
