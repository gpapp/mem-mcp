# ASR mishear corrections

Moved verbatim from AGENTS.md. The hard rules stay in AGENTS.md; the full account lives here.

## ASR Mishear Corrections

ASR gets the same words wrong every time. On one engagement `Deutche Bank` is
always misspelled, `1dp` is always `OneDP`, `NJX` is always `EngX`. A per-client
substitution dictionary fixes that once, at the point where text enters the
vault, and can be swept back over what was already stored.

**A correction is `wrong phrase -> right phrase`, scoped to one client.** Not to
the vault: `1dp` means OneDP on one engagement and nothing at all on the next, so
a global dictionary would rewrite somebody else's text. The rule is a
`:TermCorrection` node (`userId`, `clientId`, `wrong`, `right`, timestamps) and
the scope comes from the `:Transcription` row's own `clientId` — or, for a diary
entry or fact, the client it is filed under (`FOR_CLIENT`).

**The engine is `asr_corrections.py`, and it is stdlib-only.** Every rule about
matching lives there so a suite can *call* it: case-insensitive, word
boundaries, longest trigger first at each position, **one non-overlapping pass
that never chains** (so `a->b` and `b->c` cannot turn `a` into `c`), and a rule
whose right side contains its wrong side is refused (`Bank -> Deutsche Bank`
re-inserts the trigger it exists to remove; `TO -> Toronto` is fine). The right
side is emitted verbatim — there is deliberately no case guessing, because it
would turn `1dp` into `Onedp`.

**The inbound save is the reason the feature exists.** The
`process-transcription` skill saves MS Teams + ASR text that already contains the
mishears, so `_correct_inbound_text` runs inside `db_save_diary` and
`db_update_diary` whenever the entry has a client. One hook covers the GUI save,
the GUI edit, the MCP tool and the skill. **Scoped facts are corrected the same
way:** `fact_manager._correct_fact_text` runs inside `db_add_memory` and
`db_update_memory` (against the fact's `FOR_CLIENT` on edit), correcting text and
name before embedding so the stored record and its vectors agree. Two properties
are load-bearing:

- **It runs before anything derives from the text.** Keywords, participants,
  commitments, decisions, deliverables and the embedded vector all read the
  corrected body, so a search for the right spelling finds the entry. Correcting
  after the write would store the right words beside an index of the wrong ones.
- **The edit path corrects against the client the record is *filed under*, not
  only the one the caller resent.** An edit from the entry view does not repeat
  `client_id`, and reading only the argument would skip the correction for
  exactly the review step where a processed file is read.

`db_client_correction_rules` is the save path's read, and it is deliberately
**not** `db_list_corrections`: it does not resolve the client and never raises.
A save may carry a client that was deleted in another tab or a share that was
revoked, `db_save_diary` already tolerates that by dropping the scope key, and a
convenience must not turn a working save into a refused one. An unreachable
graph answers an empty list with a WARNING.

**The retroactive sweep is two steps, and the first one writes nothing.**
`db_preview_corrections` counts rows scanned, rows changed and individual
substitutions, with samples, across transcript segments, diary entries and facts;
`db_apply_corrections_to_client` does the work. The three counts are different
numbers on purpose — "nothing here" and "nothing left to do" must not read the
same.

- **Segments are patched in place.** A segment's text is the only copy, and the
  note is a separate snapshot, so a corrected segment changes nothing until
  somebody presses **Rebuild note** — which is exactly when they want the
  corrected text.
- **Diary entries and facts go through their ordinary updates.** Writing text
  directly would leave vectors (and, for diary, keywords/registers) describing
  the mishear, and the record would stop being findable by the spelling it was
  just corrected to.
- **One bad row is counted and the run continues.** A bulk repair that abandons
  the remaining rows on the fourth has nothing to say about which ones it did.

**The live socket corrects too, secondarily.** `live_stream` reads the rules
**once per connection** — a per-segment lookup would put a Neo4j round trip in
front of the microphone — and corrects `item["text"]` in `asr_reader` before the
queue, so what is *stored* is what every later note and search is built from.
The browser has already been sent the raw text: it is a transcript of what was
heard.

**The panel is in the live toolbar, because that is where a client is already
selected.** A settings-page version would need its own client picker and could
drift from the one the recording uses. **The same panel is also on each client
card's edit row in the Clients tab** — a correction belongs to a client, so that
is where a user goes to edit one — and both entry points call one
`openCorrections(scope)`, so the scope is the only difference and the two
surfaces cannot disagree. `📖 Corrections` opens a list with
add / edit / delete, **Preview changes**, and **Apply to existing records** —
which stays disabled until a dry run finds something. Apply takes the per-user
maintenance lock and answers 409 with the usual reason; preview does not, because
it writes nothing.

**The panel markup lives outside every `.page`, at body level, and that is not
tidiness.** It opened from the Clients tab too, and `.page { display: none }`
hides descendants even when the popup's own `.open` rule says `display: flex` —
so a nested overlay made the client card's button look like it did nothing while
the Live tab was not showing. Any modal reached from more than one tab belongs
beside `#share-overlay`, after the pages.

Routes: `GET` / `POST /api/live/corrections`, `PATCH` / `DELETE
/api/live/corrections/{id}`, `POST /api/live/corrections/preview` and `POST
/api/live/corrections/apply`, all behind `_require_user`.

`test_asr_corrections.py` is the 29th suite, and it **calls** the engine rather
than reading it: matching, boundaries, longest-wins, non-overlap between two
rules, no chaining, the self-containing refusal and the verbatim right side are
all behavioural, because a substitution rule is defined by what it emits. The
storage CRUD is lifted out of `live_manager.py` with `ast` (that module imports
`common`), the save hooks out of `diary_manager.py` and the call sites pinned in
`fact_manager.py`, and the preview/apply sweep driven against a fake graph —
including a preview that issues no `SET`, a failed row that does not abandon the
run, and an apply that routes diary entries and facts through their ordinary
updates rather than patching the nodes. Two harness lessons came out of writing
it and are worth keeping: **a lift harness must supply every module-level name
the lifted function reads** (`_correction_dict`, then `normalise_rule`), and
**it must match `AsyncFunctionDef` as well as `FunctionDef`** — a lift that
silently skips an async function reports "not found" about a function that is
right there.

`CorrectionSurfaceTests` pins the parts no helper test can see: every route
behind `_require_user`, the apply route's lock **and its `finally`**, the preview
route *not* taking one, the socket reading the rules once and correcting before
`queue.put_nowait`, the panel reading the client off the open recording,
refusing to edit without one, Apply disabled until a dry run, and the rule rows
escaped before they reach `innerHTML`.

**Do not apply a rule at write time but not on save.** The two halves must agree,
or a transcription corrected automatically and a diary entry or fact saved from
the same text disagree about the client's own name — which is the defect the
feature is here to remove.
