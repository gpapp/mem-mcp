# Live Manager Split Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Split `mem-mcp/src/mem_mcp/api/live_manager.py` (4,756 lines, three concerns) into four focused modules behind a permanent facade, behaviour byte-identical, the suite green at every step.

**Architecture:** `live_storage.py` (Neo4j persistence), `live_corrections.py` (correction rules), `live_jobs.py` (registries, locks, lifecycle, scheduling), `live_pipeline.py` (LLM orchestration), all in `api/`; `live_manager.py` survives as a pure re-export facade so every runtime importer keeps working untouched. Module-level imports flow one way (`storage <- jobs <- pipeline`; `corrections -> storage`); back-edges are function-local imports at call sites.

**Tech Stack:** Python 3.11, stdlib only (no new dependencies). Tests are `unittest` source-lift suites - they cannot import the modules (`common` pulls httpx), so they AST-lift named functions and stub globals. There is no linter in the project venv.

**Spec:** `docs/superpowers/specs/2026-12-22-live-manager-split-design.md` - read it first; this plan argues from it. The spec's ranges, placement calls and rulings are authoritative; where this plan's line numbers disagree with the tree, the tree wins (find sites by grep pattern).

**State before execution:** branch `2026-12-22-live-manager-split` exists off `main` (3c14e71) with the spec and this plan committed. The executor starts at Task 1.

## Global Constraints

- Pure move: no renames, no logic edits, no reordering that changes execution. Function bodies move verbatim; import statements move with the names that use them, verbatim. The two dead pipeline imports (`live_transcript.RECONSTRUCT_RESPONSE_FORMAT`, `parse_reconstruction_json`) ride with the code - removal is separate work.
- Module-level import directions: `live_storage` <- `live_jobs` <- `live_pipeline`; `live_corrections` -> `live_storage`. Back-edges are function-local at call sites only. No module-level `from live_manager import` in any of the four new modules.
- Lock invariants move as a unit, comments verbatim: `_user_lock` is acquired before `_JOB_LOCK`; `_CONTINUOUS_LOCK` stays separate from `_NOTE_LOCKS_GUARD` (the why-comment at `live_manager.py:2230-2232` moves with the code).
- Tests: lookups follow the code, assertions stay put. Never weaken or delete an assertion. The spec's inventory is a starting list; the rule "every reference site follows its names to the owning module" wins over it at build time (spec line numbers are as of `be345eb`; Appendix B is the current map at `3c14e71`).
- CRLF files: preserve line endings through every move; guard with `git -c core.whitespace=cr-at-eol,-blank-at-eof diff --check` before every commit.
- Per-step gate before committing: `py_compile` on every touched file + the six live suites + `diff --check`. None of the four new modules can be imported in the test environment, so py_compile + suites + the Appendix A import lists are the whole import-correctness net. There is no linter; do not install one without asking.
- README.md: every step that puts a module on disk adds its tree line in the same commit (`test_docs_trees.py` fails otherwise).
- Shared tree: `git status --short` before every edit round; never touch or commit foreign uncommitted edits (`logs/` is untracked - leave it). If a file you must edit carries foreign uncommitted edits, STOP and report NEEDS_CONTEXT.
- Work happens on branch `2026-12-22-live-manager-split`; main is never committed to directly.
- Project venv: `/data/opt/mem-mcp/.venv/bin/python` (repo root, not under `mem-mcp/`). Run tests from `mem-mcp/`: `../.venv/bin/python -m unittest ...`.
- Final gate (Tasks 5 and 6): all 37 test files explicitly with `MEM_SESSION_DIR=/tmp/mem-vault-test-sessions`. The AGENTS.md (33) and README (35) command lines are stale - running every `test_*.py` is the gate. Correcting those two command lines is follow-up work, not this refactor.

## Review Focus

Failure classes the spec implies that no single existing test exercises; each gets its pin in the owning task:

1. **Facade drift** - a runtime importer pulls a name the facade stopped re-exporting; fails only at container boot. Pinned by Task 5's guard class (all five importers, module-level and function-local, against the facade's export list).
2. **Import-block error in a new module** (missing or extra name) - invisible to every suite (none can import the modules); surfaces as a boot NameError. Pinned by Tasks 1-4's verbatim-copy rule against Appendix A plus py_compile; the reviewer checks each module's import block against the appendix at review time.
3. **Import cycle** between the new modules or the facade - boot ImportError. Pinned by Task 5's guard (direction rule) and the one-way landing order.
4. **Lift-helper resolution drift** - during the interim state a lifted name resolves to a stale duplicate or the wrong module. Pinned by the multi-source helpers failing loudly (missing source or missing name, naming the module) and by every step running the lift suites before committing.
5. **Lock/registry split** - registries or locks divided across modules so pipeline's direct-dict access or `with _JOB_LOCK:` no longer sees the same objects. Pinned by Task 3 moving the whole registry block verbatim (object identity survives a move) plus the reviewer's move-diff check (`git diff --color-moved` shows blocks moved, not rewritten).

## File structure

| File | Responsibility after the split |
|---|---|
| `mem-mcp/src/mem_mcp/api/live_storage.py` (new, ~1,570) | Transcriptions, segments, transcript blocks, note links, note changes, fact candidates; dict/Cypher/stamp helpers; `_resolve_scope` |
| `mem-mcp/src/mem_mcp/api/live_corrections.py` (new, ~520) | Correction rules CRUD, client rules, preview/apply, change summaries |
| `mem-mcp/src/mem_mcp/api/live_jobs.py` (new, ~1,180) | Five registries + locks, `LIVE_GATE`, job lifecycle, note history, continuous debounce, pause-pipeline state + scheduling, status queries, status-repair cluster |
| `mem-mcp/src/mem_mcp/api/live_pipeline.py` (new, ~1,390) | `_run_transcript_job`, `_refresh_transcript`, `_call_live_llm`, note compaction/reformat/commit, `_refresh_note`, `_run_note_job`, `TranscriptCommitConflict` |
| `mem-mcp/src/mem_mcp/api/live_manager.py` (facade, ~150) | Module docstring (data model) + seams index + explicit re-export list; zero definitions |
| `README.md` | Module tree gains one line per module (per step) |
| `mem-mcp/tests/test_env_wiring.py` | Gains the facade-guard class (Task 5) |
| `mem-mcp/tests/test_live_transcript.py`, `test_live_notes.py`, `test_asr_corrections.py` | Lift helpers become multi-source; pins/guards follow names (per step) |
| `docs/live-notes.md`, `docs/focused-tests.md`, `AGENTS.md` | File-ownership paragraphs updated (Task 5) |

## Move mechanics (every module task)

Tasks 1-4 follow the same procedure; each task names its specifics.

1. **Red - point the lookups first.** Every lift/pin/guard site in the four test files whose lifted or pinned names move in this task follows the code now (path swap, source-list addition, or lookup change per the task's list). Run the affected suites: they must FAIL with a missing-source or missing-name error naming the module. That failure proves the lookup really follows the code - a stale lookup would silently pass green, and the red run is the check that it did not.
2. **Move.** Create `mem-mcp/src/mem_mcp/api/<module>.py`: a one-line module docstring (what it owns + a pointer to the `live_manager.py` seams index), the import block built from Appendix A (copy each statement verbatim from `live_manager.py`'s header; keep only names the moved code references - grep each name; the appendix is a starting inventory and py_compile cannot check usage), then the moved code in original order, bodies verbatim. Interleaved helpers follow their range, not their name. Function-local imports move with their function (Appendix A pins each).
3. **Facade bridge.** In `live_manager.py`: delete the moved definitions; extend the re-import block `from <module> import (...)` with every moved name that (a) the in-file remainder of `live_manager.py` still references, or (b) any of the five runtime importers (`memory.py`, `fact_manager.py`, `diary_manager.py`, `brief_jobs.py`, `chat_manager.py`) pulls - grep them for `from live_manager import`, module-level and function-local. Interim facade completeness is not suite-verifiable; Task 5's guard is the net, so keep each step's re-imports conservative.
4. **Interim back-edges.** A moved function that calls a name whose home has not landed yet carries a function-local `from live_manager import <name>` at the call site (the pattern this module already documents and uses). Later tasks repoint each hook to its real home - the tasks name the repoints. Never leave a bare call to a not-yet-imported name: the lift suites stub globals and would not catch it, and neither would py_compile.
5. **Green + gate.** Six suites green; `py_compile` every touched file; `diff --check`; `git status --short` (no foreign edits); add the README.md tree line (existing comment style); commit by path with the task's message.

The six-suite command (from `mem-mcp/`):

```bash
../.venv/bin/python -m unittest -v tests.test_live_notes tests.test_live_transcript tests.test_asr_corrections tests.test_env_wiring tests.test_sharing tests.test_docs_trees
```

The multi-source lift helper (Task 1 creates the pattern; Tasks 2-4 grow the list):

```python
_LIFT_SOURCES = (
    "src/mem_mcp/api/live_manager.py",
    "src/mem_mcp/api/live_storage.py",
    # + live_corrections.py (Task 2), + live_jobs.py (Task 3), + live_pipeline.py (Task 4)
)
```

Mechanics: for each wanted name, scan the sources in order; the first module defining it wins; if none defines it, raise `AssertionError` naming the name and the sources searched; a listed source file that does not exist raises naming the source (loud, so a bad path shows in the red phase). Stub globals and call signatures stay exactly as they are - the call sites pass names, not paths, and must not change. `test_live_notes.py`'s lift helper (Appendix B) follows the same pattern; its per-class `PATH` constants become source lists where the class lifts across modules. The facade stays in the list for all tasks - after Task 5 it defines nothing, so every name resolves from the other sources.

---

### Task 1: `live_storage.py` - persistence concerns

**Files:**
- Create: `mem-mcp/src/mem_mcp/api/live_storage.py`
- Modify: `mem-mcp/src/mem_mcp/api/live_manager.py` (remove moved defs; facade re-imports)
- Modify: `mem-mcp/tests/test_live_transcript.py` (multi-source lift helper; `db_delete_transcription` pin)
- Modify: any test site in the four test files that lifts/pins a name from the moved range (grep; Appendix B is the map)
- Modify: `README.md` (tree line)

**Interfaces:**
- Consumes: the spec's module-table row for `live_storage.py` (range 105-2194 minus the correction block 489-1005; `LIVE_GATE`@110 and `TranscriptCommitConflict`@116 stay in `live_manager.py` - no STORAGE function references either); Appendix A's STORAGE import list.
- Produces: module `live_storage.py` owning the storage surface; `live_manager.py` re-exporting every moved name its remainder and the five importers pull; the multi-source lift-helper pattern Tasks 2-4 grow.

- [ ] **Step 1: Baseline.** From `mem-mcp/`, run the six suites and record the counts in the task report (all green expected). `git status --short` - note any foreign edits; do not touch them.
- [ ] **Step 2: Red.** In `test_live_transcript.py`, make `_lift_manager_functions` multi-source (the pattern above; source list = `live_manager.py` + `live_storage.py`) and point the `db_delete_transcription` body pin (Appendix B: L3848) at `live_storage.py`. Run `tests.test_live_transcript` - it must FAIL (missing source `live_storage.py`). Then grep the four test files for every name in the moved range; every lift/pin site among them follows now (source list or path). Re-run: still red, for the same reason.
- [ ] **Step 3: Move.** Create `live_storage.py` per Move mechanics: range 105-2194 minus 489-1005, minus `LIVE_GATE`@110 and `TranscriptCommitConflict`@116. Import block from Appendix A (STORAGE list; drop `LiveNoteError` here unless the moved code references it - it rides with `TranscriptCommitConflict` into `live_pipeline.py` in Task 4). `db_delete_transcription` keeps its local `fact_manager.db_delete_memory` import (moves with the function) and gains interim local imports for the four `clear_*` jobs hooks it calls (`clear_continuous_state`, `clear_note_history`, `clear_pause_pipeline_state`, `clear_transcript_job_state`) - from `live_manager` for now; Task 3 repoints them to `live_jobs`. Delete the moved defs from `live_manager.py`; extend the facade re-imports.
- [ ] **Step 4: Green + gate.** Six suites green; `../.venv/bin/python -m py_compile src/mem_mcp/api/live_storage.py src/mem_mcp/api/live_manager.py`; `git -c core.whitespace=cr-at-eol,-blank-at-eof diff --check`; README.md tree line for `live_storage.py`; commit by path: `refactor(live): move storage concerns into live_storage.py`.

### Task 2: `live_corrections.py` - correction rules

**Files:**
- Create: `mem-mcp/src/mem_mcp/api/live_corrections.py`
- Modify: `mem-mcp/src/mem_mcp/api/live_manager.py` (remove the correction block; facade re-imports)
- Modify: `mem-mcp/tests/test_asr_corrections.py` (lift-helper source path; call sites unchanged)
- Modify: any test site that lifts/pins a correction-block name (`release_note_segments`, `_correction_dict`, `_summarise_*`, `db_apply_corrections_to_client`)
- Modify: `README.md` (tree line)

**Interfaces:**
- Consumes: the spec's row (block 489-1005, still sitting in `live_manager.py` after Task 1); the two local imports into `diary_manager`/`fact_manager` that move with `db_apply_corrections_to_client`.
- Produces: module `live_corrections.py`; facade re-exports for the correction surface (`db_client_correction_rules` et al.).

- [ ] **Step 1: Red.** Point `test_asr_corrections.py`'s `_lift_manager` source path (Appendix B: L240) at `live_corrections.py`; its missing-name error (L266) should name the module. Grep the other test files for correction-block names; any lift/pin site follows now. Run `tests.test_asr_corrections` - must FAIL (missing source).
- [ ] **Step 2: Move.** Create `live_corrections.py`: block 489-1005, bodies verbatim. Verify `release_note_segments`'s def line: inside 489-1005 -> it moves here (with its `clear_note_history` interim local import from `live_manager`); outside -> it already moved with storage in Task 1 (say so in the report). Import block: module-level `from live_storage import (...)` for the storage helpers the moved code calls (grep), plus the externals the moved code references (`asr_corrections`, `client_manager`, `common`, `live_notes` - copy verbatim from `live_manager.py`'s header). Local imports: `diary_manager.update_diary` and `fact_manager.update_memory` move with `db_apply_corrections_to_client`; interim local imports of `notify_live_segments_stored`/`schedule_note_pipeline` from `live_manager` (Task 3 repoints them to `live_jobs`). There is no linter - the import block rests on grep + py_compile + the suites; the reviewer checks it against the moved code's actual references.
- [ ] **Step 3: Green + gate.** Six suites green; `py_compile` both files; `diff --check`; README.md tree line; commit: `refactor(live): carve correction rules into live_corrections.py`.

### Task 3: `live_jobs.py` - registries, lifecycle, scheduling

**Files:**
- Create: `mem-mcp/src/mem_mcp/api/live_jobs.py`
- Modify: `mem-mcp/src/mem_mcp/api/live_manager.py` (remove the jobs block and `LIVE_GATE`; facade re-imports)
- Modify: `mem-mcp/src/mem_mcp/api/live_storage.py` and `live_corrections.py` (repoint the interim hook imports to `live_jobs`)
- Modify: `mem-mcp/tests/test_live_notes.py` (job-lift paths; lift helper multi-source), `test_live_transcript.py` (source list += `live_jobs.py`; job-name lifts; the L4206 guard's interim lookup change)
- Modify: `README.md` (tree line)

**Interfaces:**
- Consumes: the spec's row (range 2216-3367 plus `LIVE_GATE`@110; the status-repair cluster 2463-2573 stays; the lock comments at 2230-2232 move verbatim); Appendix A's JOBS list plus the storage names JOBS calls (module-level `from live_storage import`: `_now`, `_require_driver`, the `db_*` reads the JOBS->STORAGE edges name).
- Produces: module `live_jobs.py` owning the registries/locks/lifecycle/scheduling; the hooks in storage and corrections now import `live_jobs` for their `clear_*`/`notify_*`/`schedule_*` targets.

- [ ] **Step 1: Red.** Point the job-lift sites in `test_live_notes.py` (Appendix B map: L1149 PATH + L1174 msg, L1444 helper, L2682, L4250, L4363, L4428, L6433 PATH + L6464 msg - follow per lifted name; storage/correction names already followed in Tasks 1-2) at `live_jobs.py`; make its lift helper multi-source; `ContinuousSchedulerTests` lifts across modules, so its PATH becomes the source list (`live_jobs.py` + `live_pipeline.py` - the pipeline name fails loudly until Task 4, which is correct). In `test_live_transcript.py`: source list += `live_jobs.py`; change the L4206-4216 guard's `FunctionDef` lookup to "defined OR re-exported in `live_manager.py`" (union of top-level `FunctionDef` names and `ImportFrom` names) - the assertion stays, the lookup follows; Task 5 verifies it has collapsed to the re-export set. Run the suites - must FAIL (missing source `live_jobs.py`).
- [ ] **Step 2: Move.** Create `live_jobs.py`: range 2216-3367 plus `LIVE_GATE`@110, bodies and comments verbatim (the registry block moves as a unit - object identity survives a move, so pipeline's direct-dict access and `with _JOB_LOCK:` behave identically after the move). Import block: Appendix A JOBS list + module-level `from live_storage import (...)`. Repoint the hooks: `live_storage.py`'s `db_delete_transcription` `clear_*` imports and `live_corrections.py`'s `notify_live_segments_stored`/`schedule_note_pipeline` (and `release_note_segments`'s `clear_note_history`, wherever it lives) now import from `live_jobs`. The two spawn sites (`start_note_job`, `start_transcript_job`) keep their local imports pointing at `live_manager` - `_run_note_job`/`_run_transcript_job` have not moved yet; Task 4 repoints them. Facade bridge (`LIVE_GATE` + the job names the importers/remainder pull).
- [ ] **Step 3: Green + gate.** Six suites green; `py_compile` all touched files; `diff --check`; README.md tree line; commit: `refactor(live): move job machinery into live_jobs.py`.

### Task 4: `live_pipeline.py` - LLM orchestration

**Files:**
- Create: `mem-mcp/src/mem_mcp/api/live_pipeline.py`
- Modify: `mem-mcp/src/mem_mcp/api/live_manager.py` (remove the pipeline block and `TranscriptCommitConflict`; facade re-imports)
- Modify: `mem-mcp/src/mem_mcp/api/live_jobs.py` (spawn-site local imports repoint to `live_pipeline`)
- Modify: `mem-mcp/tests/test_env_wiring.py` (the `live_source` read + the L345-348 pins), `test_live_notes.py` (L6651 pin), `test_live_transcript.py` (L3907 pin; source list += `live_pipeline.py`; pipeline-lift classes)
- Modify: `README.md` (tree line)

**Interfaces:**
- Consumes: the spec's row (range 3370-4756 plus `TranscriptCommitConflict`@116); Appendix A's PIPELINE list (the two dead imports ride); module-level `from live_storage` and `from live_jobs` for the pipeline's callees; `from live_corrections` if `release_note_segments` landed there and `_refresh_note` calls it.
- Produces: module `live_pipeline.py` owning the job runners and note generation; `live_jobs.py` spawn sites import `_run_note_job`/`_run_transcript_job` from it; `test_env_wiring.py`'s source pins read `live_pipeline.py`.

- [ ] **Step 1: Red.** In `test_env_wiring.py`, find where `live_source` is read from disk (Appendix B: the pins are at L345-348; the read site was not pinned - grep for it) and point it at `live_pipeline.py`; both `assertIn`s stay put. Point `test_live_notes.py`'s L6651 pin (`include_template_tool=...` inside `_refresh_note`'s body) and `test_live_transcript.py`'s L3907 pin (`_refresh_transcript` body) at `live_pipeline.py`; source list += `live_pipeline.py`; pipeline-lift classes follow. Run the suites - must FAIL (missing source).
- [ ] **Step 2: Move.** Create `live_pipeline.py`: range 3370-4756 plus `TranscriptCommitConflict` (still subclassing `live_notes.LiveNoteError`, which the module imports), bodies verbatim. Import block: Appendix A PIPELINE list + module-level `from live_storage`/`from live_jobs` (+ `from live_corrections` if needed). `_commit_note_window`'s local `fact_manager` imports move with the function. Repoint `live_jobs.py`'s two spawn-site local imports to `live_pipeline`. Facade bridge.
- [ ] **Step 3: Green + gate.** Six suites green; `py_compile` all touched files; `diff --check`; README.md tree line; commit: `refactor(live): move LLM orchestration into live_pipeline.py`.

### Task 5: facade completion, guard class, docs

**Files:**
- Modify: `mem-mcp/src/mem_mcp/api/live_manager.py` (pure facade + seams index)
- Modify: `mem-mcp/tests/test_env_wiring.py` (guard class next to `FacadeExportTests`)
- Modify: `README.md`, `docs/live-notes.md` (L169-172 ownership paragraph), `docs/focused-tests.md` (lift-path mentions), `AGENTS.md` (source-layout and Live Notes file lists)
- Verify: `mem-mcp/tests/test_live_transcript.py` L4206-4216 guard (should need no change - Task 3's union lookup has collapsed to the re-export set)

**Interfaces:**
- Consumes: the five importers' pull sets (grep-derived, not from memory); the spec's facade section.
- Produces: the final facade (zero definitions) and the guard class that keeps it honest.

- [ ] **Step 1: Derive the export list.** Grep the five runtime importers (`memory.py`, `fact_manager.py`, `diary_manager.py`, `brief_jobs.py`, `chat_manager.py`) for every name pulled from `live_manager` - module-level and function-local `ImportFrom` - plus any `import live_manager` attribute use. Cross-check the spec's approximate list (`db_client_correction_rules`, `release_note_segments`, `LIVE_GATE`, `NoteJobDeferred`, `NoteJobBusy`, `TranscriptCommitConflict`, `LIVE_LLM_MAX_INTERVAL_SEC`, `NOTE_CATEGORY`, `TRANSCRIPTION_STATUSES`); grep wins. Underscore-private names stay out - tests lift them from source.
- [ ] **Step 2: Guard first (red).** Add the guard class to `test_env_wiring.py` (source-level AST only - none of the five importers is importable in the test env): (a) every `ImportFrom` name (module-level and function-local) with `module=="live_manager"` in each of the five importers appears in `live_manager.py`'s re-export set (its `ImportFrom` names); (b) direction rule - every module-level `ImportFrom` in `live_storage.py`/`live_jobs.py`/`live_pipeline.py` pointing at the five live modules follows the arrows (`jobs->storage`, `pipeline->storage`, `pipeline->jobs`, `corrections->storage`); no module-level import of `live_manager` in any of the four; (c) `live_manager.py` defines zero top-level `FunctionDef`/`ClassDef`. Run it - must FAIL against the current (still-bridging) facade.
- [ ] **Step 3: Facade (green).** Rewrite `live_manager.py` as the pure facade: keep the module docstring (the data-model paragraph), add the seams index (which concern lives in which module + the import-direction rule), one explicit re-export block covering exactly the derived list. Zero definitions. The guard class passes.
- [ ] **Step 4: Docs.** README.md: the `live_manager.py` tree line's comment becomes "facade" and the four new lines settle in. `docs/live-notes.md` L169-172 file-ownership paragraph. `docs/focused-tests.md` lift-path mentions. `AGENTS.md` source-layout and Live Notes file lists - `git status --short` first: the concurrent session edits AGENTS.md; if it carries foreign uncommitted edits, STOP and report NEEDS_CONTEXT; edit only the lines this refactor owns.
- [ ] **Step 5: Full gate + commit.** All 37 test files explicitly:

```bash
cd mem-mcp && MEM_SESSION_DIR=/tmp/mem-vault-test-sessions \
  ../.venv/bin/python -m unittest -v $(for f in tests/test_*.py; do echo "tests.${f%.py}"; done)
```

  All green. `diff --check`. Commit: `refactor(live): finish the facade and pin its export surface`.

### Task 6: landing

No code changes - this task lands the branch.

- [ ] **Step 1:** `git status --short` - clean except untracked `logs/` expected.
- [ ] **Step 2:** If `main` moved since the branch: `git rebase main` (keep the branch linear), resolve conflicts (README.md and AGENTS.md are the likely collision points with the concurrent dashboard work), then re-run the full 37-test gate on the rebased tree - green before merging.
- [ ] **Step 3:** Merge: `git switch main && git merge --ff-only 2026-12-22-live-manager-split` (ff when main has not moved; a merge commit is acceptable only if the rebase was messy - the gui split landed as merge `be345eb`).
- [ ] **Step 4:** `git branch -d 2026-12-22-live-manager-split`.
- [ ] **Step 5:** Do NOT push; do NOT deploy - both stay the user's call. Report the merge SHA and the full-gate result.

---

## Appendix A: import lists (AST-derived at `be345eb`, edge map)

Starting inventories. Copy each statement verbatim from `live_manager.py`'s header; keep only names the moved code actually references (grep each name); add any name the moved code references that the list missed. py_compile checks syntax only - a missing or extra import is invisible to the suites; the reviewer checks each block against the moved code at review time.

**`live_storage.py`** (Task 1):
- `common`: `get_neo4j`, `logger` (`LIVE_BACKGROUND_SUMMARIZE` only if the moved code references it - it belongs to `LIVE_GATE`, which stays out until Task 3)
- `asr_corrections`: `apply_corrections`, `normalise_rule`
- `client_manager`: `_resolve_client_by_id`, `_resolve_context_by_id`
- `live_notes`: `LIVE_FACT_LIMIT`, `load_note_template`, `rank_fact_candidates` (`LiveNoteError` rides with `TranscriptCommitConflict` to Task 4 - drop unless referenced)
- `live_transcript`: `render_reconstructed_text`
- stdlib: `asyncio`, `datetime`/`timezone`, `json`, `uuid`, `Optional`

**`live_corrections.py`** (Task 2): no edge-map list (carved out after the map was built) - derive by grep of the moved block's references. Module-level: `from live_storage import (...)` for the storage helpers it calls, plus externals (`asr_corrections`, `client_manager`, `common`, `live_notes` as referenced).

**`live_jobs.py`** (Task 3):
- `common`: `LARGE_MODEL`, `LIVE_BACKGROUND_SUMMARIZE`, `logger`, `publish_db_event`
- `live_notes`: `LIVE_CONTINUOUS_DEBOUNCE_MS`, `LiveNoteTooLong`, `RecordingActiveError`, `TranscriptReconstructionPending`, `build_live_prompt`, `live_output_budget`, `note_template_instructions`, `segment_windows`
- `live_transcript`: `blocks_to_note_segments`
- stdlib: `asyncio`, `copy`, `hashlib`, `json`, `threading`, `Optional`
- module-level `from live_storage import`: `_now`, `_require_driver`, `db_get_transcript`, `db_get_transcription`, `db_list_transcript_blocks`, `db_list_reconstructable_segments`, `db_get_note_for_transcription`, `db_get_note_references`, `db_note_fact_candidates`, `db_mark_all_segments_dirty`, `db_update_transcription` (the JOBS->STORAGE edges; verify by grep at move time)
- `LIVE_GATE` is defined here (moves from `live_manager.py`@110; needs `live_notes.LivePriorityGate` + `common.LIVE_BACKGROUND_SUMMARIZE` at module level)

**`live_pipeline.py`** (Task 4):
- `common`: `ASR_WS_URL`, `LARGE_LLM_URL`, `LARGE_MODEL`, `LIVE_BACKGROUND_SUMMARIZE`, `SMALL_LLM_URL`, `SMALL_MODEL`, `logger`, `publish_db_event`
- `sessions` (`vault_sessions`): `get_asr_token` (reached only via `asyncio.to_thread`, as today)
- `llm_harness`: `LLMCall`; also `httpx`
- `live_notes`: `COMPACT_SYSTEM_PROMPT`, `STRUCTURE_SYSTEM_PROMPT`, `DEFAULT_NOTE_TEMPLATE`, `LIVE_CONTEXT_TOKENS`, `LIVE_NOTE_MAX_CHARS`, `LIVE_SAMPLING`, `LIVE_SAMPLING_RETRY`, `LIVE_TOOL_ROUNDS`, `LIVE_WINDOW`, `LiveNoteError`, `LiveNoteTooLong`, `RecordingActiveError`, `append_note_block`, `asr_unload_url`, `assistant_note_turn`, `build_compaction_prompt`, `build_live_prompt`, `build_note_response_format`, `build_structure_prompt`, `is_repeat_abort`, `live_history_chars`, `live_output_budget`, `load_note_template`, `note_blocks`, `note_predict_cap`, `note_reference_fallback`, `note_structure_problem`, `note_system_prompt`, `note_tools`, `note_template_instructions`, `parse_note_json`, `rebuild_window_chars`, `replace_note_block`, `segment_windows`, `strip_block_markers`
- `live_transcript`: `RECONSTRUCT_SYSTEM_PROMPT`, `blocks_to_note_segments`, `build_reconstruct_prompt`, `build_reconstruct_response_format`, `parse_reconstruction_result` - plus the two dead imports that ride: `RECONSTRUCT_RESPONSE_FORMAT`, `parse_reconstruction_json`
- stdlib: `asyncio`, `uuid`, `Optional`
- module-level `from live_storage import` / `from live_jobs import` for the pipeline's callees (the PIPELINE->STORAGE and PIPELINE->JOBS edge lists; verify by grep at move time), `from live_corrections import release_note_segments` only if it landed there

**Function-local imports (pin lines at `be345eb`; they move with their functions):**
- L459, `db_delete_transcription`: `fact_manager.db_delete_memory` -> lives in `live_storage.py` from Task 1
- L867, `db_apply_corrections_to_client`: `diary_manager.update_diary` -> `live_corrections.py` at Task 2
- L920, same function: `fact_manager.update_memory` -> `live_corrections.py` at Task 2
- L4117, `_commit_note_window`: `fact_manager.db_add_memory`, `db_update_memory` -> `live_pipeline.py` at Task 4

**Interim back-edge imports (created per task, repointed later):**
- Task 1: `db_delete_transcription` -> `clear_continuous_state`, `clear_note_history`, `clear_pause_pipeline_state`, `clear_transcript_job_state` (from `live_manager`; repoint to `live_jobs` at Task 3)
- Task 2: `release_note_segments` -> `clear_note_history`; `db_apply_corrections_to_client` -> `notify_live_segments_stored`, `schedule_note_pipeline` (from `live_manager`; repoint at Task 3)
- Task 3: `start_note_job` -> `_run_note_job`; `start_transcript_job` -> `_run_transcript_job` (from `live_manager`; repoint to `live_pipeline` at Task 4)

## Appendix B: test-site map (current tree, `3c14e71`)

Line numbers as of `3c14e71`; find each site by its grep pattern, not its number. Call sites that pass names (not paths) never change.

**`test_live_transcript.py`:**
- L36-57 `_lift_manager_functions` helper (source path L47; missing-name `AssertionError` L57) - becomes multi-source at Task 1; the 20 call sites (L631-L4933, incl. L1808-1815 passing `_refresh_transcript`/`schedule_pause_pipeline`/`schedule_note_pipeline`) pass names and do not change.
- L3848 `db_delete_transcription` body pin -> `live_storage.py` (Task 1).
- L3907 `_refresh_transcript` body pin -> `live_pipeline.py` (Task 4).
- L4206-4216 guard `test_pause_pipeline_entry_points_are_reexported_through_memory`: L4206-4207 AST-parses `live_manager.py`, L4209 collects top-level `FunctionDef` names, L4213-4216 parses `memory.py`'s `from live_manager import` names. Task 3: the `FunctionDef` lookup becomes "defined OR re-exported" (union with `ImportFrom` names). Task 5: verify it has collapsed to the re-export set (facade defines nothing) - no further change. The sibling test right below parses only `memory.py` and survives unchanged.

**`test_live_notes.py`:**
- L833 comment "executors live in live_manager" - prose; update when the executors move (Task 3/4).
- L1149 `PATH = "mem-mcp/src/mem_mcp/api/live_manager.py"` + L1174 fail-msg (`ContinuousSchedulerTests`; lifts 5 job functions + `_run_note_job`) -> source list `live_jobs.py` + `live_pipeline.py` (Task 3).
- L1444-1453 lift helper (path built at L1453) -> multi-source (Task 1 onward).
- L2682 `PATH`; L2799 source read; L4250 `self._share._read(...)`; L4363 `test_share_endpoints._read(...)`; L4428 `PATH`; L4940 source read + L4973 compile-with-filename string; L5058 path join + L5081 fail-msg - each follows its lifted/pinned names' owning module.
- L6433 `PATH` (`LiveContinuationCacheTests`; lifts continuation-cache helpers - JOBS names) + L6464 fail-msg -> `live_jobs.py` (Task 3).
- L6645 `test_share_endpoints._read(...)`; the `include_template_tool=not template_state["id"]` pin assertion is at L6651 (inside `_refresh_note`'s body) -> `live_pipeline.py` (Task 4).

**`test_env_wiring.py`:**
- The two source pins `model=model or SMALL_MODEL` and `model=SMALL_MODEL, base_url=SMALL_LLM_URL` are at L345-348, asserted against a variable `live_source` (the read site was not pinned - grep for it; it lives in this file). The strings live in `_call_live_llm`/`_refresh_transcript` -> the read path follows to `live_pipeline.py` at Task 4; both `assertIn`s stay put. L333-334 is a DIFFERENT test (scope classification must use SMALL_MODEL) - not the live source pin; leave it.

**`test_asr_corrections.py`:**
- L228 `_lift_manager` helper (source path L240; missing-name error L266; L182 comment) - path follows to `live_corrections.py` at Task 2. Call sites L284, L525, L560, L755, L802, L897, L925 pass names and do not change.