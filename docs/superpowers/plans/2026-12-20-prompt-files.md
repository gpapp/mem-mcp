# Prompt Files Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Move every shipping LLM prompt's prose out of Python and into `mem-mcp/templates/prompts/<area>/<name>.md`, read by one small loader, with the assembled prompt text byte-identical to today's.

**Architecture:** `core/prompts.py` resolves `templates/prompts` `__file__`-relative (the same convention as `api/gui.py`'s Jinja loader) and exposes `load_prompt(name)`, which strips exactly one trailing editor newline. Each module keeps its module-level constant names and assigns them from `load_prompt(...)` at import, so every consumer, test and pin is unchanged. Tool descriptions, JSON schemas, builders and `core/matching_utils.py`'s literal stay in code.

**Tech Stack:** Python 3.11 stdlib only (the loader imports `os`), existing unittest suites, `templates/` shipped by `Dockerfile`'s `COPY . .`.

**Spec:** `docs/superpowers/specs/2026-12-20-prompt-files-design.md` - read it first; it carries the layout, the naming rule and the settled builder-check calls.

## Global Constraints

- **Byte-identical prompt text.** No wording, spacing or newline change rides along with the move. The anti-goal is absolute: a migration that "improves" a prompt is a failure.
- `load_prompt` lives in `mem-mcp/src/mem_mcp/core/prompts.py`, imports only `os`, resolves `PROMPTS_DIR` from `__file__` (`..`, `..`, `..`, `templates`, `prompts`), strips exactly one trailing newline, and raises `RuntimeError` naming the file and path when it is missing.
- No templating engine and no `.format()` on file content beyond what the call site already did (`briefing` keeps its `{headings}` `.replace()`; files may contain literal braces).
- Tool/function descriptions and JSON schemas, `api/mcp_skills.py`'s MCP prompt templates, `scripts/model_bench.py`'s own bench prompts, and `core/matching_utils.py`'s people-candidate sentence stay in code.
- `core/matching_utils.py` keeps its import guard (documented exception); `model_bench` keeps AST-lifting that one variable and calls `load_prompt` for everything else.
- A migrated source-text pin keeps both properties: the text pin moves to the file, and a source pin asserts the module still assigns the constant from `load_prompt("<name>")` and the call site uses it.
- Every changed Python file passes `python3 -m py_compile`; `git -c core.whitespace=cr-at-eol diff --check` is clean; tests run from `mem-mcp/` as `python3 -m unittest tests.<module>`.

## Review Focus

1. **A one-byte prompt drift** - the loader's newline rule and the file-writing step must reproduce each constant exactly; the migration asserts equality before replacing the literal (Task 1's tests, Task 2/3's identity checks).
2. **A prompt file that never ships** - `templates/prompts` must be inside the Docker build context (`COPY . .`); a file outside `templates/` would work locally and 500 at boot in the image (Task 1 path test; Task 4 full suite).
3. **A pin that stops guarding the call site** - after a migration the source pin must still prove the function uses the constant, not just that the file contains the words (Task 3's AST pins in `test_matching_regressions`).
4. **model_bench measuring different text than ships** - `shipping_prompts()` must read the same files the app reads, with its key set unchanged (Task 2, `test_model_bench`).
5. **The loader reading the wrong tree** - `PROMPTS_DIR` is `__file__`-relative; a test that patches it to a temp dir must prove the path composition, not just the read (Task 1).

---

### Task 1: The prompt loader

**Files:**
- Create: `mem-mcp/src/mem_mcp/core/prompts.py`
- Test: `mem-mcp/tests/test_prompts.py`

**Interfaces:**
- Consumes: nothing.
- Produces: `PROMPTS_DIR: str` (absolute path to `mem-mcp/templates/prompts`), `load_prompt(name: str) -> str` where `name` is a slash path without the `.md` extension (`"live/note-system"`), returning the file text with exactly one trailing newline removed, or raising `RuntimeError("prompt file '<name>' is missing at <path>")`.

- [ ] **Step 1: Write the failing tests**

```python
import os
import shutil
import tempfile
import unittest

import prompts


class PromptLoaderTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        saved = prompts.PROMPTS_DIR
        prompts.PROMPTS_DIR = self.dir
        self.addCleanup(setattr, prompts, "PROMPTS_DIR", saved)

    def _write(self, name, text):
        path = os.path.join(self.dir, *name.split("/")) + ".md"
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)

    def test_a_file_is_read_with_one_trailing_newline_stripped(self):
        self._write("live/note-system", "rules\n")
        self.assertEqual(prompts.load_prompt("live/note-system"), "rules")

    def test_a_prompt_that_ends_with_a_newline_keeps_it(self):
        self._write("live/compact-system", "rules\n\n")
        self.assertEqual(prompts.load_prompt("live/compact-system"), "rules\n")

    def test_leading_newlines_are_kept(self):
        self._write("live/note-template-instruction", "\n\nUse {headings}.")
        self.assertEqual(prompts.load_prompt("live/note-template-instruction"),
                         "\n\nUse {headings}.")

    def test_a_file_without_a_trailing_newline_is_read_whole(self):
        self._write("brief/system", "rules")
        self.assertEqual(prompts.load_prompt("brief/system"), "rules")

    def test_a_missing_prompt_names_the_file_and_path(self):
        with self.assertRaises(RuntimeError) as caught:
            prompts.load_prompt("live/nope")
        self.assertIn("live/nope", str(caught.exception))
        self.assertIn(self.dir, str(caught.exception))
```

- [ ] **Step 2: Run to verify RED**

Run: `python3 -m unittest tests.test_prompts -v`
Expected: `ModuleNotFoundError: No module named 'prompts'`.

- [ ] **Step 3: Implement `mem-mcp/src/mem_mcp/core/prompts.py`**

```python
"""prompts.py - the shipped prompt files, read through one loader.

Prompt prose lives in templates/prompts/<area>/<name>.md so it can be
edited and diffed without touching Python. They are shipped assets
(Dockerfile `COPY . .`) read once at import, so a missing file fails at
boot, not mid-request.
"""

import os

PROMPTS_DIR = os.path.normpath(os.path.join(
    os.path.dirname(__file__), "..", "..", "..", "templates", "prompts"))


def load_prompt(name: str) -> str:
    """Read one shipped prompt; `name` is its slash path without the .md.

    Exactly one trailing newline is stripped - the newline an editor adds -
    so a prompt that genuinely ends with a newline is stored with a blank
    line at end of file. Nothing else is transformed.
    """
    path = os.path.join(PROMPTS_DIR, *name.split("/")) + ".md"
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    except OSError as exc:
        raise RuntimeError(
            f"prompt file {name!r} is missing at {path}") from exc
    return text[:-1] if text.endswith("\n") else text
```

- [ ] **Step 4: Run to verify GREEN**

Run: `python3 -m unittest tests.test_prompts -v`
Expected: PASS (5 tests).

- [ ] **Step 5: Commit**

```bash
python3 -m py_compile mem-mcp/src/mem_mcp/core/prompts.py
git -c core.whitespace=cr-at-eol diff --check
git add mem-mcp/src/mem_mcp/core/prompts.py mem-mcp/tests/test_prompts.py
git commit -m "feat(prompts): read shipped prompt prose from templates/prompts"
```

---

### Task 2: Move the non-live prompts and rewire the bench

**Files:**
- Modify: `mem-mcp/src/mem_mcp/domain/briefing.py`, `domain/migrate_client_context.py`, `domain/client_manager.py`, `domain/diary_manager.py`, `domain/fact_manager.py`, `api/gui.py`, `api/mcp_tools.py`, `scripts/model_bench.py`
- Create: `mem-mcp/templates/prompts/brief/system.md`, `scope/classify-system.md`, `scope/match-system.md`, `extract/asr-preamble.md`, `extract/diary-keywords-task.md`, `extract/diary-people-task.md`, `search/rewrite-system.md`, `merge/draft-people-system.md`, `merge/draft-system.md`, `merge/review-system.md`
- Test: `mem-mcp/tests/test_matching_regressions.py`, `test_model_bench.py`, `test_briefing.py`, `test_vault_migration.py` (check only)

**Interfaces:**
- Consumes: `load_prompt(name)` from Task 1.
- Produces: every moved prompt keeps its module-level constant name (`briefing.SYSTEM_PROMPT`, `migrate_client_context._SCOPE_SYSTEM`, `client_manager._SCOPE_MATCH_SYSTEM`, `diary_manager._EXTRACT_PREAMBLE`/`_KEYWORD_EXTRACT_TASK`/`_PEOPLE_EXTRACT_TASK`, `fact_manager.SEARCH_REWRITE_SYSTEM` - promoted from the local `system` variable) assigned from `load_prompt(...)`; `model_bench.shipping_prompts()` reads `load_prompt` for those and keeps AST-lifting only `matching_utils.resolve_people_candidates`'s `system`.

- [ ] **Step 1: Baseline**

Run from `mem-mcp/`: `python3 -m unittest tests.test_matching_regressions tests.test_model_bench tests.test_briefing tests.test_people_extraction`
Expected: OK. These are the suites that pin the text being moved.

- [ ] **Step 2: Migrate one constant at a time, proving identity first**

For each (module, constant, target) pair, from `mem-mcp/`:

```bash
mkdir -p templates/prompts/<area>
python3 -c "import <module>; open('templates/prompts/<area>/<name>.md','w').write(<module>.<CONSTANT> + '\n')"
python3 -c "import <module>; from prompts import load_prompt; assert <module>.<CONSTANT> == load_prompt('<area>/<name>'), '<name>'"
```

The second command must pass before you replace the literal. Then replace the literal with `load_prompt("<area>/<name>")` (add `from prompts import load_prompt` at the top of the module) and re-run the suites from Step 1 for that module. A constant that ends with `"\n"` lands as a blank line at EOF by construction of the `+ '\n'` write; a constant starting with newlines keeps them.

Map: `briefing.SYSTEM_PROMPT` -> `brief/system`; `migrate_client_context._SCOPE_SYSTEM` -> `scope/classify-system`; `client_manager._SCOPE_MATCH_SYSTEM` -> `scope/match-system`; `diary_manager._EXTRACT_PREAMBLE` -> `extract/asr-preamble`, `_KEYWORD_EXTRACT_TASK` -> `extract/diary-keywords-task`, `_PEOPLE_EXTRACT_TASK` -> `extract/diary-people-task`; the query-rewrite `system` in `fact_manager.rewrite_search_query` -> promote to `SEARCH_REWRITE_SYSTEM = load_prompt("search/rewrite-system")` and `search/rewrite-system.md` holds the base sentence only (the `no_dates` suffix stays in code); the two merge-draft `system` strings in `gui.py` -> `merge/draft-people-system` and `merge/draft-system`; `mcp_tools.review_system` -> `merge/review-system`.

- [ ] **Step 3: Update the migrated pins**

- `tests/test_matching_regressions.py`: every pin that AST-reads `_SCOPE_SYSTEM` text now reads `templates/prompts/scope/classify-system.md` for the text **and** asserts `migrate_client_context.py` assigns `_SCOPE_SYSTEM` from `load_prompt("scope/classify-system")` and that the classifier call site uses `_SCOPE_SYSTEM`.
- `tests/test_people_extraction.py`: it has no prompt pins - confirm by running it, change nothing.
- `tests/test_vault_migration.py`: the prompt reference at :1719 is a docstring - no change.

Run: `python3 -m unittest tests.test_matching_regressions tests.test_briefing tests.test_people_extraction tests.test_vault_migration`
Expected: OK.

- [ ] **Step 4: Rewire `model_bench.shipping_prompts()`**

Replace the AST lifts of `_SCOPE_SYSTEM`, `_EXTRACT_PREAMBLE`, `_KEYWORD_EXTRACT_TASK`, `_PEOPLE_EXTRACT_TASK` and the `fact_manager` rewrite `system` with `load_prompt(...)` calls (import `prompts` - it is stdlib-only). Keep the AST lift for `matching_utils.resolve_people_candidates`'s `system` (the documented exception) and the key set unchanged.

Run: `python3 -m unittest tests.test_model_bench -v`
Expected: PASS, including the key-set pin and `len(scope) > 3000`.

- [ ] **Step 5: Commit**

```bash
python3 -m py_compile mem-mcp/src/mem_mcp/domain/briefing.py mem-mcp/src/mem_mcp/domain/migrate_client_context.py mem-mcp/src/mem_mcp/domain/client_manager.py mem-mcp/src/mem_mcp/domain/diary_manager.py mem-mcp/src/mem_mcp/domain/fact_manager.py mem-mcp/src/mem_mcp/api/gui.py mem-mcp/src/mem_mcp/api/mcp_tools.py mem-mcp/scripts/model_bench.py
git -c core.whitespace=cr-at-eol diff --check
git -C /data/opt/mem-mcp add mem-mcp/src mem-mcp/scripts mem-mcp/tests mem-mcp/templates
git commit -m "refactor(prompts): move the non-live prompt prose into templates/prompts"
```

---

### Task 3: Move the live prompts

**Files:**
- Modify: `mem-mcp/src/mem_mcp/api/live_notes.py`, `api/live_transcript.py`
- Create: `mem-mcp/templates/prompts/live/note-system.md`, `note-general-system.md`, `note-template-instruction.md`, `note-templates/<id>.md` (one per `NOTE_TEMPLATES` key), `compact-system.md`, `structure-system.md`, `reconstruct-system.md`, `note-template-loaded-instruction.md`, `language-directive.md`
- Test: `mem-mcp/tests/test_live_notes.py`, `test_live_transcript.py`

**Interfaces:**
- Consumes: `load_prompt`.
- Produces: `live_notes.LIVE_SYSTEM_PROMPT`, `GENERAL_NOTE_SYSTEM_PROMPT`, `NOTE_TEMPLATE_INSTRUCTION`, `NOTE_TEMPLATES` (same keys; only `instructions` comes from files), `COMPACT_SYSTEM_PROMPT`, `STRUCTURE_SYSTEM_PROMPT`, `NOTE_TEMPLATE_LOADED_INSTRUCTION`, and the language-directive prose; `live_transcript.RECONSTRUCT_SYSTEM_PROMPT` (prose only - the code still appends `RECONSTRUCT_OUTPUT_SCHEMA`).

**Sequencing:** `api/live_notes.py` may carry another session's uncommitted edit in this shared working tree. If `git status` shows it modified by someone else, do not revert or edit around it - wait for it to land or ask the controller.

- [ ] **Step 1: Baseline**

Run from `mem-mcp/`: `python3 -m unittest tests.test_live_notes tests.test_live_transcript`
Expected: OK. These 316+214 text pins are the safety net for the move.

- [ ] **Step 2: Migrate one constant at a time with the identity check**

Same procedure as Task 2 Step 2: write each file as `constant + '\n'`, assert `load_prompt(<name>) == constant`, then replace the literal with the loader call, then re-run the two suites.

Map: `LIVE_SYSTEM_PROMPT` -> `live/note-system`; `GENERAL_NOTE_SYSTEM_PROMPT` -> `live/note-general-system`; `NOTE_TEMPLATE_INSTRUCTION` -> `live/note-template-instruction`; each `NOTE_TEMPLATES[tid]["instructions"]` -> `live/note-templates/<tid>` (keep `label` and `description` in the dict literal, instructions loaded per key); `COMPACT_SYSTEM_PROMPT` -> `live/compact-system`; `STRUCTURE_SYSTEM_PROMPT` -> `live/structure-system`; `RECONSTRUCT_SYSTEM_PROMPT` -> `live/reconstruct-system`; `NOTE_TEMPLATE_LOADED_INSTRUCTION` -> `live/note-template-loaded-instruction`; the fixed prose `language_directive()` returns -> `live/language-directive` with the language interpolated exactly as today.

- [ ] **Step 3: Re-run the suites**

Run: `python3 -m unittest tests.test_live_notes tests.test_live_transcript -v`
Expected: PASS, unchanged test count.

- [ ] **Step 4: Commit**

```bash
python3 -m py_compile mem-mcp/src/mem_mcp/api/live_notes.py mem-mcp/src/mem_mcp/api/live_transcript.py
git -c core.whitespace=cr-at-eol diff --check
git -C /data/opt/mem-mcp add mem-mcp/src/mem_mcp/api mem-mcp/templates
git commit -m "refactor(prompts): move the live note and reconstruction prompts to files"
```

---

### Task 4: Docs, design status and full verification

**Files:**
- Modify: `docs/superpowers/specs/2026-12-20-prompt-files-design.md` (status line)
- Modify: `AGENTS.md` only if a cross-cutting rule is now wrong (it names `templates/` for the dashboard - add prompt files to that sentence if it reads as an exhaustive list)
- Test: the full 32-module documented suite from `AGENTS.md`

**Interfaces:**
- Consumes: Tasks 1-3.
- Produces: green full suite and a design doc marked shipped.

- [ ] **Step 1: Update the docs**

Design status line to `approved and shipped`; check `docs/llm-harness.md` and `docs/live-notes.md` for sentences that name where prompts live and correct them if the move makes them false.

- [ ] **Step 2: Run the full documented suite**

From `mem-mcp/`, run the exact 32-module command in `AGENTS.md` (Focused Tests) with a generous timeout; check the exit status first.
Expected: OK.

- [ ] **Step 3: Commit**

```bash
git -c core.whitespace=cr-at-eol diff --check
git -C /data/opt/mem-mcp add docs AGENTS.md
git commit -m "docs(prompts): record the prompt files layout as shipped"
```
