# Prompt Files Design

Status: proposed - 2026-12-20

## Intent and the why

Every LLM prompt in mem-mcp is a Python string literal buried in the module that uses it: six thousand characters of note-rewriting rules inside `api/live_notes.py`, the scope classifier in `domain/migrate_client_context.py`, the brief rules in `domain/briefing.py`. Editing them means editing code (diff noise, quoting escapes, no syntax highlighting), and nobody can see the whole prompt set at a glance or diff a prompt across releases without reading Python.

Move the prose to files under `mem-mcp/templates/prompts/`, next to the other text assets the app already ships (`dashboard.html`, `live-worklet.js`, `skills/*.md`), loaded by one small helper. The code keeps the shape (which prompt, formatted with what), the files keep the words.

## Goals

- Every shipping LLM prompt's prose lives in a file under `templates/prompts/`, readable and editable without touching Python.
- The assembled prompt text is **byte-identical** to today's - no wording change rides along with the move.
- One loader (`core/prompts.py`) with the same `__file__`-relative path convention as `api/gui.py:297-299`, failing loudly at import when a file is missing.
- Tests keep pinning prompt text; source-text pins move to reading the prompt files.

## Non-goals

- Tool/function descriptions and JSON schemas (`brief_tools()`, `LIVE_TOOLS`, `LOAD_NOTE_TEMPLATE_TOOL`, FastMCP docstrings) - they are API contracts, not prose, and the model reads them as part of the request shape.
- The user-facing MCP prompt templates in `api/mcp_skills.py` - they are shown to humans, not sent to a model.
- `scripts/model_bench.py`'s own benchmark prompts - they are bench fixtures, not shipping text.
- Any templating engine: no Jinja for prompts, no `.format()` on file content beyond what the call site already did.
- Per-user or runtime-editable prompt overrides - files are shipped assets, read at import.

## Anti-goals

Anything that changes a prompt's text, even by one space: that silently changes model behaviour and breaks the KV-prefix reuse the harness is built around. A migration that "improves" a prompt while moving it is a failure.

## Constraints

- `templates/` is located `__file__`-relative (`api/gui.py:297-299`) and shipped by `Dockerfile`'s `COPY . .`; `docker-compose` mounts only logs/backup/htpasswd/sessions, so new prompt files ship on rebuild, no compose change.
- The loader precedent already in the tree is `skill_catalogue.default_skills_dir()` + `open()`; there is no `pkgutil`/`importlib.resources` anywhere.
- Existing tests pin prompt sentences heavily: `test_live_notes` (316 `assertIn`), `test_live_transcript` (214), `test_briefing` (91), `test_people_extraction` (35, reads `diary_manager.py` source), `test_matching_regressions` (29), `test_model_bench` (the `shipping_prompts()` key set and `len(scope) > 3000`), `test_vault_migration`.
- `scripts/model_bench.py:443 shipping_prompts()` AST-lifts prompt constants and local `system` variables out of source; it must be rewired when text leaves the source.

## Approaches

- **A - move the LLM prompt prose (chosen).** System prompts, template-instruction blocks and extraction task text go to files; tool descriptions, schemas and builder logic stay in code. One loader, one naming scheme, model_bench imports the assembled constants. Best value per unit of risk; keeps the request shape in code.
- **B - only the large system prompts.** Smaller churn, but leaves half the prompts in source and two conventions to explain.
- **C - everything prompt-ish, tool descriptions and MCP templates included.** Largest churn against the least payoff: descriptions are contracts that change with code, and the user-facing templates are not LLM prompts.

The user chose A.

## The design

### Layout and naming

`<area>/<role>-<kind>.md`, kebab-case, `kind` one of `system`, `instruction`, `task`, `template`:

```
templates/prompts/
  live/note-system.md            live/note-general-system.md
  live/note-template-instruction.md
  live/note-templates/general.md            (one per note template id)
  live/compact-system.md         live/structure-system.md
  live/reconstruct-system.md
  brief/system.md
  scope/classify-system.md       scope/match-system.md
  extract/asr-preamble.md        extract/diary-keywords-task.md
  extract/diary-people-task.md
  people/candidates-system.md
  search/rewrite-system.md
  merge/draft-system.md          merge/review-system.md
```

### The loader

`mem-mcp/src/mem_mcp/core/prompts.py` (dependency-light, stdlib only):

```python
PROMPTS_DIR = os.path.normpath(os.path.join(
    os.path.dirname(__file__), "..", "..", "..", "templates", "prompts"))

def load_prompt(name: str) -> str:
    """Read one shipped prompt file; `name` is its slash path without .md."""
    path = os.path.join(PROMPTS_DIR, *name.split("/")) + ".md"
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read().rstrip("\n")
    except OSError as exc:
        raise RuntimeError(f"prompt file {name!r} is missing at {path}") from exc
```

- The trailing newline (or several) is stripped so a normal text editor file maps to the exact constant; no other transformation.
- Call sites load at import into the same module-level names (`LIVE_SYSTEM_PROMPT = load_prompt("live/note-system")`), so every consumer, test and pin keeps working unchanged and a missing file fails at boot, not mid-request.
- Interpolation stays exactly where it is: files hold the literal text as the constant had it, including `{headings}` in the brief (still `.replace()`d at call time) and any braces in JSON examples. No `.format()` is introduced.

### What moves, what stays

Moves: `live_notes` `LIVE_SYSTEM_PROMPT`, `GENERAL_NOTE_SYSTEM_PROMPT`, `NOTE_TEMPLATE_INSTRUCTION`, the six `NOTE_TEMPLATES` blocks, `COMPACT_SYSTEM_PROMPT`, `STRUCTURE_SYSTEM_PROMPT`; `live_transcript` `RECONSTRUCT_SYSTEM_PROMPT`; `briefing` `SYSTEM_PROMPT`; `diary_manager` `_EXTRACT_PREAMBLE`, `_KEYWORD_EXTRACT_TASK`, `_PEOPLE_EXTRACT_TASK`; `migrate_client_context` `_SCOPE_SYSTEM`; `client_manager` `_SCOPE_MATCH_SYSTEM`; the people-candidate system sentence in `matching_utils.resolve_people_candidates` and the query-rewrite system in `fact_manager.rewrite_search_query` (promoted to module-level named constants so bench can import them); the merge-draft and review system prompts in `gui.py`/`mcp_tools.py`.

Stays: every user-turn builder's assembly logic (list joins, ordering, conditional sections - `build_live_prompt`, `build_reconstruct_prompt`, `build_prompt`, `build_compaction_prompt`, `build_structure_prompt` and friends), all tool schemas/descriptions, JSON response formats, and the short single-sentence instructions passed inline.

### Migration

Constant by constant, never retyped: write each file from the live constant (`python -c "from live_notes import LIVE_SYSTEM_PROMPT; ..."` in the app's import path, or a one-off snippet), replace the literal with the loader call, run the focused suite for that module, commit. Prompts in files another session is editing (`api/live_notes.py`) come last, after that edit lands.

### Tests

- New `tests/test_prompts.py` (dependency-light): the directory resolves under `templates/prompts`; `load_prompt` strips only trailing newlines; a missing name raises `RuntimeError` naming the path; every `.md` under the directory is non-empty and referenced by some `load_prompt(` call in the source (orphan guard).
- Existing value pins (the 316/214/91/29 groups) are untouched: they assert on the constants, whose values do not change.
- Source-text pins that read the Python file for prompt text move to reading the prompt file: `test_people_extraction.py` (35 pins against `diary_manager.py`).
- `model_bench.shipping_prompts()` imports the assembled constants from their modules instead of AST-lifting them; `test_model_bench.py`'s key set and size assertions stay green. `test_vault_migration.py:1719`'s prompt reference is checked and updated if it reads source.

## Settled in the builder check (my calls)

- **`model_bench` stays stdlib-only** and calls `load_prompt()` directly (`core/prompts.py` imports only `os`). It never imports `fact_manager`/`diary_manager`/`migrate_client_context`, so it stays runnable on a host without DB drivers and still measures the same shipped text. `shipping_prompts()` keeps its key set; its AST-lift of the two `matching_utils`/`fact_manager` local `system` variables is replaced by `load_prompt(...)` reads, and `test_model_bench` keeps pinning the key set.
- **`core/matching_utils.py` is the one documented exception.** Its import guard (`{os, re, json, difflib, time, typing}` only) is load-bearing: the people-candidate system sentence stays a literal there, and `BindConfidenceExampleTests`' pin on it is untouched. `model_bench` keeps AST-lifting that one variable.
- **Trailing-newline rule is byte-preserving:** `load_prompt` strips exactly one trailing newline (the editor convention). A constant that genuinely ends with `"\n"` (`COMPACT_SYSTEM_PROMPT`, `STRUCTURE_SYSTEM_PROMPT`) is stored with a blank line at end of file, so the loader returns the original bytes; a prompt that starts with newlines keeps them at the top of the file. `tests/test_prompts.py` pins both cases with temporary files.
- **Partly-computed prompts keep their computation:** `live/reconstruct-system.md` holds only the prose, and the code still appends `RECONSTRUCT_OUTPUT_SCHEMA`; `search/rewrite-system.md` holds the base sentence and the no-dates suffix stays in code. The file is never a frozen copy of a code-owned schema.
- **`NOTE_TEMPLATES` files hold only the `instructions` field** per template id; `label` and `description` stay in code (the description feeds the tool schema). `NOTE_TEMPLATE_LOADED_INSTRUCTION` and `language_directive()` are prompt prose too and move (`live/note-template-loaded-instruction.md`, `live/language-directive.md`).
- **Migrated source-text pins keep both properties:** the text pin moves to the prompt file, and a source pin asserts the module still assigns the constant from `load_prompt("<name>")` and that the call site uses it. This matters where the suite cannot import the module (DB drivers), e.g. `test_matching_regressions`' AST reads of `_SCOPE_SYSTEM`. `test_vault_migration:1719` is a docstring reference only - no change.
- **Merge-draft is two files:** `merge/draft-people-system.md` and `merge/draft-system.md` (the two variants under one local name in `gui.py`), plus `merge/review-system.md` for the `mcp_tools` review prompt.

## Left to the builder

- The final per-prompt filenames (the scheme above is the rule; one or two may read better differently).
- Whether the orphan guard is worth its maintenance, or a manifest is cleaner.
- How to sequence around a concurrent session's uncommitted `live_notes.py` edit.
