# Live Manager Split: `live_manager.py` - Design

Date: 2026-12-22
Status: approved (2026-12-22)

## Intent

`mem-mcp/src/mem_mcp/api/live_manager.py` is 4,756 lines in one module
holding three distinct concerns: Neo4j persistence for the live-notes stack
(transcriptions, segments, transcript blocks, note links - and correction
rule management), the in-process job machinery (five module-global
registries with their locks, job lifecycle, debounced continuous scheduling,
the pause pipeline), and the LLM orchestration (transcript reconstruction
and note generation/update). Two functions are 400+ lines each
(`_refresh_transcript` 418, `_refresh_note` 494).

The point is the same one the `gui.py` split served (see
`2026-12-21-monolith-refactor-design.md`): **agent-friendliness and
maintainability**. An agent changing the correction preview, the pause
pipeline, or the note window commit should read one focused module, not
carry a 4.7k-line monolith in context. The success measure is that, not
architectural elegance.

## Goals

1. Every resulting file has one clear owner and is small enough to read
   whole (target: nothing over ~1,600 lines).
2. Behavior is unchanged. This is a move, not a rewrite: no renames, no
   logic edits, no reordering that changes execution. Import blocks move
   with the names that use them, verbatim - no mid-refactor cleanup.
3. The full focused suite stays green after every step: the live suites
   per step, all 37 test files at the end (the AGENTS.md and README
   command lines are stale - 33 and 35 of 37 - so the final gate runs
   every `test_*.py` explicitly).
4. The seams are documented: `live_manager.py` keeps its module docstring
   (the data-model paragraph) and gains an index saying where each concern
   now lives.
5. Every runtime importer keeps working unchanged through the facade:
   `memory.py`, `fact_manager.py`, `diary_manager.py`, `brief_jobs.py`,
   `chat_manager.py`, `routes_live.py`/`routes_admin.py` (via `mem.`),
   and `server.py`'s lifespan.

## Non-goals

- No logic changes, renames, or test weakening. Tests' *lookups* follow
  the code; their assertions stay put (the `tests/source_lookup.py`
  pattern the gui split established).
- No changes to `live_notes.py`, `live_transcript.py`, `asr_corrections.py`
  (stdlib-only properties stay intact).
- No moving the new modules out of `api/` - AGENTS.md places the live
  stack there, and bare imports keep working through the `server.py`
  sys.path shim.
- No updating the runtime importers to import the new modules directly.
  The facade covers them; that is optional follow-up work, not this
  refactor.
- No dropping the two dead imports found in the pipeline import block
  (`live_transcript.RECONSTRUCT_RESPONSE_FORMAT`,
  `live_transcript.parse_reconstruction_json`): they ride with the code.
  Cleanup is separate.

## Anti-goals (this refactor fails if...)

- A test is weakened or deleted to make a move pass.
- A "while I'm here" fix changes behavior and hides inside the move diff.
- `live_manager.py` becomes a placeholder while a new giant appears
  somewhere else (the split must distribute, not relocate, the weight).
- Any module-level import cycle exists between the new modules.

## Constraints

- No new dependencies.
- Bare imports only (`server.py` puts `src/mem_mcp/{core,domain,api}` on
  `sys.path`); the new modules live in `api/` and import each other by
  bare name.
- The test suites cannot import `live_manager` (it pulls `common` ->
  httpx): they lift named functions out of the source file with `ast`
  and stub the imports. Four suites hard-code the path
  `src/mem_mcp/api/live_manager.py` - `test_live_transcript.py` (one
  lift helper with 20 call sites, 2 source pins, 1 AST guard),
  `test_live_notes.py` (~12 path/read sites), `test_asr_corrections.py`
  (1 lift helper), `test_env_wiring.py` (1 source read). The split
  therefore breaks every lift test unless its path follows the code -
  this is the main test work, not an afterthought.
- The files are CRLF: preserve line endings through the moves (the edit
  tool round-trips them; `git -c core.whitespace=cr-at-eol,-blank-at-eof
  diff --check` guards).
- Python 3.11 target; `py_compile` after every step.
- The working tree is shared with a concurrent session: all work happens
  on a branch; `git status --short` before every edit round; foreign
  uncommitted edits are never touched.
- The deployed container runs this code - behaviour preservation is a
  hard gate, verified by the suites, not by eye.

## Approaches considered

1. **Facade + four new modules (chosen).** Move the code into
   `live_storage.py`, `live_corrections.py`, `live_jobs.py`,
   `live_pipeline.py`; keep `live_manager.py` as a thin facade re-exporting
   the public surface.
   - For: every step is verifiable (the suites guard both halves), the
     diffs are reviewable moves, and every importer - including the
     `memory.py` re-export chain that feeds `routes_live.py` - keeps
     working untouched. Same shape as the `gui.py` split the team just
     landed.
   - Against: a fifth file to keep in sync when the surface changes;
     mitigated by a guard test pinning the facade's exports.
2. **No facade - update every importer in the same change.** Cleaner end
   state, but the diff touches `memory.py`, `fact_manager.py`,
   `diary_manager.py`, `brief_jobs.py`, `chat_manager.py` at once, and
   the lift tests still need path updates either way. The facade is one
   file instead of six touched files per step. Rejected for staging.
3. **Class-based reorganisation** (a `JobRunner`/`LiveStore` object
   graph). A rewrite disguised as a refactor: the job lifecycle has no
   tests beyond source lifts, so the reorganisation would be unverifiable.
   Rejected - it fails the anti-goal list.

## The design

### Module table

AST-verified ranges in the file (commit `be345eb`; re-verified
unchanged at `3c14e71`, so the ranges stand):

| New module | Owns | Source range | Target size |
|---|---|---|---|
| `live_storage.py` | transcriptions, segments, transcript blocks, note links, note changes, fact candidates; dict/Cypher/stamp helpers, `_resolve_scope` | 105-2194 minus the correction block (489-1005) | ~1,570 |
| `live_corrections.py` | correction rules CRUD, client rules, preview/apply, change summaries | 489-1005 | ~520 |
| `live_jobs.py` | the five registries + locks, `LIVE_GATE`, job lifecycle (`_set_job`, `_announce`, `_publish_job_event`, `_job_public`, pruning, staleness), note history, continuous debounce, pause pipeline state + scheduling, `start_note_job`/`start_transcript_job`/`schedule_*`/`regenerate_transcript`, status queries, the status-repair cluster (`_safe_transcription_status`, `_repair_stale_recording`, `repair_stale_recording_status`, `db_reset_dead_session_statuses`) | 2216-3367 plus `LIVE_GATE` (110) | ~1,180 |
| `live_pipeline.py` | `_run_transcript_job`, `_refresh_transcript`, `_call_live_llm`, `_compact_note`, `_reformat_note`, `_note_update_payload`, `_commit_note_window`, `_refresh_note`, `_run_note_job`, `TranscriptCommitConflict` | 3370-4756 plus 116 | ~1,390 |
| `live_manager.py` (facade) | module docstring (data model) + seams index + explicit re-export list | - | ~150 |

Placement calls (mine, from the usage evidence):

- **`LIVE_GATE` goes to `live_jobs.py`.** It is process runtime state
  (who is recording), read by JOBS and PIPELINE functions and by
  `brief_jobs.py`/`chat_manager.py` through the facade; no STORAGE
  function touches it. `live_notes.py` cannot host it - instantiating
  `LivePriorityGate` there would import `common` and break the
  stdlib-only property.
- **`TranscriptCommitConflict` goes to `live_pipeline.py`.** It is
  defined in the storage range but raised (line 3776) and caught (line
  3402) entirely inside the pipeline functions. It keeps subclassing
  `live_notes.LiveNoteError`, which `live_pipeline.py` already imports.
- **The status-repair cluster stays in `live_jobs.py`** (2463-2573):
  contiguous, and its callers are the job lifecycle
  (`start_note_job`, `_run_note_job`) and routes via `mem.`. Moving it
  to storage would split the jobs block into non-contiguous pieces for
  no ownership gain.
- **Correction management is carved out** rather than staying in
  storage: it has its own owner (the corrections panel), its own test
  focus (`test_asr_corrections.py` lifts exactly those functions), and
  carving it keeps `live_storage.py` readable. Its `db_apply_corrections_to_client`
  carries the two function-local imports into `diary_manager`/`fact_manager`
  with it.

### Import directions (the cycle resolution)

Module-level edges form one direction, lowest first:

```
live_storage  <-  live_jobs  <-  live_pipeline
      ^                ^              |
      |                |              |
live_corrections ------+--------------+
      (corrections imports storage helpers;
       pipeline imports both storage and jobs)
live_manager (facade) -> all four
```

The back-edges - storage reaching into jobs, jobs reaching into pipeline -
are **function-local imports at the call sites**, the same cycle-avoidance
pattern this module already documents and uses (its docstring, and the
four existing local imports into `fact_manager`/`diary_manager`):

- `live_storage.py`: `db_delete_transcription` -> local import of
  `clear_continuous_state`, `clear_note_history`, `clear_pause_pipeline_state`,
  `clear_transcript_job_state`; `release_note_segments` -> local import
  of `clear_note_history`.
- `live_corrections.py`: `db_apply_corrections_to_client` -> local
  imports of `notify_live_segments_stored`, `schedule_note_pipeline`
  (plus the two it already does locally into `diary_manager`/`fact_manager`).
- `live_jobs.py`: `start_note_job` and `start_transcript_job` -> local
  import of `_run_note_job` / `_run_transcript_job` at their
  `asyncio.create_task` sites.

Local imports execute at call time, when every module is fully loaded,
so none of them can cycle. The only module-level cross-imports are the
one-directional ones above; a guard (test step) asserts no module-level
import points against the direction.

State and lock invariants (they move as a unit, unchanged):

- The five registries (`_NOTE_JOBS`, `_TRANSCRIPT_JOBS`, `_NOTE_HISTORY`,
  `_CONTINUOUS`, `_PAUSE_PIPELINES`) and their locks live together in
  `live_jobs.py`. `live_pipeline.py` mutates the same module objects
  through its imports - object identity is preserved by a move, so
  direct-dict access and `with _JOB_LOCK:` behave identically.
- Keep `_CONTINUOUS_LOCK` separate from `_NOTE_LOCKS_GUARD` (the comment
  at 2230-2232 explains why: no existing lock is held while a debounce
  task is created or kicked). Keep the `_user_lock` -> `_JOB_LOCK`
  acquisition order. Both comments move with their code.

### The facade

`live_manager.py` keeps:

- its module docstring (the data-model paragraph - still true, and it
  is the index the next agent reads), extended with a seams map: which
  concern lives in which module and the import-direction rule;
- explicit `from ... import (...)` re-exports of the full public surface:
  every name `memory.py` imports today (~45, the list at its line 56),
  plus `db_client_correction_rules`, `release_note_segments`, `LIVE_GATE`,
  `NoteJobDeferred`, `NoteJobBusy`, `TranscriptCommitConflict`,
  `LIVE_LLM_MAX_INTERVAL_SEC`, `NOTE_CATEGORY`, `TRANSCRIPTION_STATUSES`,
  and anything else a runtime importer pulls. Derived by grep of the five
  importers, not from memory.

Underscore-private names stay in their modules; tests lift them from
source, so the facade does not need them.

### Tests follow the code (inventory)

The rule wins over the list: **every reference site follows its names to
the module that owns them at build time.** The table is the starting
inventory (generated from the tree at `be345eb`; the coupled test files
moved at `3c14e71`, so the line numbers below are stale by a few - find
each site by its grep pattern, not its number); any further site found
while building follows the same rule. Assertions stay put; only lookups
move. Prefer `source_lookup.py`'s helpers where a test reads whole files.

| Test site | What it does | New path |
|---|---|---|
| `test_asr_corrections.py::_lift_manager` (L228ff) | lifts correction CRUD + apply | `live_corrections.py` |
| `test_live_notes.py` L1149 `ContinuousSchedulerTests` | lifts 5 job functions **plus** `_run_note_job` into one namespace | lifts from `live_jobs.py` **and** `live_pipeline.py` (the lift helper reads both sources) |
| `test_live_notes.py` L1444 lift helper, L2682, L4430 | job/pipeline function lifts | `live_jobs.py` / `live_pipeline.py` per lifted name |
| `test_live_notes.py` L2799, L4252, L4365, L4942, L5060, L1801 | source reads / name pins | per pinned name's new module |
| `test_live_notes.py` L6433 `LiveContinuationCacheTests.PATH` | lifts the continuation-cache helpers (JOBS names) | `live_jobs.py` |
| `test_live_notes.py` L6651 | pins `include_template_tool=...` inside `_refresh_note`'s body | `live_pipeline.py` (step 4) |
| `test_env_wiring.py` L345-348 | pins `model=model or SMALL_MODEL` and `model=SMALL_MODEL, base_url=SMALL_LLM_URL` strings (they live in `_call_live_llm`/`_refresh_transcript`) | `live_pipeline.py`; both `assertIn`s unchanged |
| `test_live_transcript.py` L36 `_lift_manager_functions` (20 call sites, L631-L4933) | lifts named top-level functions into one namespace and calls them | the helper becomes multi-source via an explicit source-list constant that grows as each module lands (the facade stays in the list until step 5); the missing-name error names the module it could not find. The 20 call sites pass names, not paths - they do not change. |
| `test_live_transcript.py` L3848 / L3907 | source pins on the `db_delete_transcription` / `_refresh_transcript` bodies | `live_storage.py` (step 1) / `live_pipeline.py` (step 4) |
| `test_live_transcript.py` L4206-4216 guard | AST-parses `live_manager.py`'s top-level `FunctionDef`s and asserts `schedule_pause_pipeline`/`schedule_note_pipeline` are defined there and re-exported through `memory.py` | the `FunctionDef` lookup is replaced by the facade's re-export set (its `ImportFrom` names - the same shape as the `memory.py` parse already inside the test); the names stay asserted, now via the owning module. The sibling test at L4240 parses only `memory.py` and survives unchanged. **Decision (mine):** the property is "the entry points are provided and re-exported", so the lookup moves to the facade's export list - the assertion is preserved, not weakened. |

One new guard test (source-level AST, no import - none of the five
runtime importers is importable in the test environment): **every name
imported from `live_manager` by any of the five runtime importers
(`memory.py`, `fact_manager.py`, `diary_manager.py`, `brief_jobs.py`,
`chat_manager.py` - module-level *and* function-local `ImportFrom` nodes)
appears in the facade's re-export list**, and no module-level import in
`live_storage.py`/`live_jobs.py`/`live_pipeline.py` points against the
direction rule above. It is **a class added to `test_env_wiring.py`**
(next to `FacadeExportTests`, which guards the `mem.X` chain one level
up) - not a new `test_*.py` file, so the suite count the README claims
(still 36) does not change. The wider all-importers shape follows the
gui split's last commit (`82ca1ef`, which widened its facade guard to
the whole api source) - **decision (mine)**.

### Staged landing

One commit per module; the suite green at every step.

- **Step 0** - branch off `main` (`git status --short` first; the tree is
  shared). Baseline run: the four live suites + full suite, record counts.
- **Step 1** - `live_storage.py`: move 105-2194 minus the correction
  block (489-1005). `LIVE_GATE` (110) and `TranscriptCommitConflict` (116)
  stay in `live_manager.py` until their homes (steps 3 and 4) - no
  STORAGE function references either, so the move is clean. The facade
  re-imports every moved name. Test lookups that lift/pin storage names
  follow in this commit (incl. `test_live_transcript.py` L3848 and the
  lift helper's first source-list entry). README.md gains the module's
  tree line - `test_docs_trees.py` runs per step and fails the moment a
  module exists on disk without one. `py_compile` + live suites +
  `diff --check`. Commit.
- **Step 2** - `live_corrections.py`: move 489-1005 out of
  `live_storage.py`'s territory (it still sits in `live_manager.py`'s
  file until this step); module-level import of its storage helpers;
  the two local imports into `diary_manager`/`fact_manager` move with
  `db_apply_corrections_to_client`. `test_asr_corrections.py` path
  follows; README.md tree line. Commit.
- **Step 3** - `live_jobs.py`: move 2216-3367 plus `LIVE_GATE`;
  module-level imports from `live_storage.py`; the storage hooks become
  the local imports listed above; the two spawn sites keep local imports
  pointing at `live_manager` until step 4 lands. `test_live_notes.py`
  job-lift paths (incl. L6433) follow; README.md tree line. Commit.
- **Step 4** - `live_pipeline.py`: move 3370-4756 plus
  `TranscriptCommitConflict`; module-level imports from `live_storage.py`
  and `live_jobs.py`; the two spawn sites in `live_jobs.py` repoint
  their local imports to `live_pipeline`. `test_env_wiring.py` L345-348,
  `test_live_notes.py` L6651, `test_live_transcript.py` L3907 and the
  pipeline-lift classes follow; README.md tree line. Commit.
- **Step 5** - facade completion: `live_manager.py` becomes pure facade +
  seams index; add the guard class to `test_env_wiring.py`; docs update
  (README.md - the `live_manager.py` tree line's comment becomes "facade"
  and the four new lines settle in; `docs/live-notes.md` L169-172
  file-ownership paragraph; `docs/focused-tests.md` lift-path mentions;
  `AGENTS.md` source-layout and Live Notes file lists); all 37 test
  files run explicitly (not the stale AGENTS.md/README command lines);
  `diff --check`; commit.
- **Step 6** - landing: merge into `main` locally, the established
  pattern (the gui split landed as merge `be345eb`; the chat work merged
  at the user's choice). Before merging: `git status --short` (the tree
  is shared), rebase the branch onto `main` if `main` moved while the
  steps were made (the branch stays linear), and the full suite green on
  the merged tree. Push and deploy stay the user's call.

Verification per step: `py_compile` on every new/changed module;
`python3 -m unittest -v tests.test_live_notes tests.test_live_transcript
tests.test_asr_corrections tests.test_env_wiring tests.test_sharing
tests.test_docs_trees` (run from `mem-mcp/` with the repo-root venv);
`git -c core.whitespace=cr-at-eol,-blank-at-eof diff --check`. Step 5
and the landing gate run **all 37 test files explicitly** with
`MEM_SESSION_DIR=/tmp/mem-vault-test-sessions`: the AGENTS.md command
lists 33 modules and the README's lists 35 (both missing
`test_call_context`, `test_chat`, `test_dashboard_split`,
`test_route_table`), so neither list is the gate - every `test_*.py`
is. Correcting those two command lines is follow-up work, not this
refactor.

Diffs must stay move-readable: `git diff --color-moved` on each commit
should show blocks moving, not rewritten.

### Builder-check rulings (all mine, 2026-12-22)

A fresh reviewer read this doc cold and found three wrong or incomplete
claims in the first draft; all were verified against the tree and
corrected above. The rulings it surfaced, so they can be checked while
reading:

1. `test_live_transcript.py` **is in scope** - the first draft claimed
   otherwise, which was wrong: its lift helper (20 call sites), 2 source
   pins and 1 AST guard all reference `live_manager.py`. Inventory
   corrected.
2. The L4203 guard's `FunctionDef` lookup is replaced by the facade's
   re-export set - the assertion is preserved, not weakened.
3. Every step that adds a module updates `README.md`'s module tree
   (`test_docs_trees.py` enforces it per step); the new guard is a class
   in `test_env_wiring.py`, not a new file, so the suite count stays 37
   (what the README claims).
4. The guard covers all five runtime importers (module-level *and*
   function-local), not just `memory.py` - following the gui split's
   `82ca1ef` widening.
5. The test inventory is a starting list; the rule ("every lookup
   follows its names") wins over it at build time.
6. Landing: the split merges into `main` locally after step 5 (step 6);
   push/deploy stay the user's call.

### Size estimate

~4,700 lines moved across six commits. The test work is the largest
part, not the move: one lift helper becomes multi-source (20 call sites
keep their names), ~12 `test_live_notes.py` lookups, 2 source pins, 1
guard-lookup redesign, 1 new guard class, README.md gains a tree line
per step. Doc files: README.md, `docs/live-notes.md`,
`docs/focused-tests.md`, `AGENTS.md`. The moves themselves are
mechanical; the risk concentrates in the lift tests, which is why every
step runs them before committing.

## What's left to the builder

- The exact per-name placement of the interleaved helpers (the dict
  helpers follow their data: `_transcription_dict`/`_segment_dict`/`_stamp`
  to storage, `_correction_dict`/`_summarise_*` to corrections).
- The multi-source lift helper's exact mechanics (explicit source list
  that grows per step; keep the stub globals and the call signatures
  exactly as they are - the 20 call sites must not change).
- Deriving the facade's re-export list by grep of the five runtime
  importers (not from this doc's approximate list).
- The README.md tree-line wording for each module (follow the tree's
  existing comment style).
- Commit messages and keeping each diff move-clean.