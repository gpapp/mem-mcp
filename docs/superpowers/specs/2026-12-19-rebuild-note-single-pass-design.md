# Rebuild Note: one pass over the transcript, no history carry

## Intent

"Rebuild note" (`POST /api/live/transcriptions/{id}/reprocess` with
`mode:"all"`) must reconstruct the whole note from the whole transcript in as
few model calls as the context allows, and fail loudly instead of looping
through doomed windows.

## What happens today (evidence)

- `_refresh_note` (`live_manager.py`) turns every reconstructed block into one
  note segment; every block has `boundary=True`
  (`live_transcript.py:786`), and `segment_windows` closes a window at every
  boundary (`live_notes.py:1334-1338`). A 23-block rebuild is therefore 23
  sequential LLM calls, each ~20 s.
- Each window's turn is appended back into `history` and handed to the next
  window (`live_manager.py:4521, 4628`), so window N re-evaluates windows
  1..N-1. `prompt_eval_count` grew 6649 → 31376 over six windows; history was
  >85% of everything evaluated.
- `prompt_chars` only counts the current user message, and the app's
  `live_output_budget` believes `MEM_LIVE_CONTEXT_TOKENS` (65536). On the
  Ollama server from the failing run the real ceiling was 32768, so the server
  truncated the tail - the system prompt carrying the JSON contract - and cut
  answers mid-JSON ("no JSON object", "Invalid \escape"). The retry re-sent the
  same history and failed the same way: "did not produce a usable answer
  twice".
- The note call passes no JSON grammar (`live_manager.py:4513-4523`), though
  the reconstruction call does (`3462-3474`), and `_reformat_note` runs after
  every window, so a wall-of-text note paid an extra call per window.

Note: the failing log run predates `e4dc841` and ran the whole note pipeline
on the small model. The history carry, boundary-per-block windowing, missing
grammar and per-window re-format are all still in HEAD.

## Goals

- A rebuild of a normal transcript is **one** note call; a very long one is a
  few size-packed windows, never one per block.
- No window re-reads another window: history is not carried inside a rebuild.
- A malformed or truncated answer is retried with a different sampling, and a
  second failure is a clear error, not a silent wall-of-text loop.
- The app's context arithmetic matches the context the server actually serves.

## Non-goals

- Incremental note updates (`mode:"unconsumed"`) keep their current windowing
  and continuation-history behaviour. (The same O(N²) argument may apply, but
  it is not this change.)
- Reconstruction from raw ASR segments is untouched.
- No change to the note JSON contract, the tools, or the note template
  catalog.

## Anti-goals

- Losing transcript text to make a window fit: packing never splits or drops
  a segment.
- Trading a formatting failure for a content rewrite: the re-format pass keeps
  its retention check.

## Approaches considered

1. **Single-pass rebuild (picked).** Pack all blocks into one window when they
   fit the note budget; otherwise pack by size into the fewest windows.
   Drop the history carry, add a JSON grammar, keep the strict parse, and run
   the structure repair once at the end. Matches the user's expectation and
   fixes the growth and the fragility together.
2. **Packed windows only.** Same packing but no single-pass special case,
   always windowed. Safer incremental patch, but a 20-block transcript that
   fits one prompt still takes several calls.
3. **Minimal.** Only stop the history carry. Fixes the growth but leaves the
   call count and the JSON fragility.

## The design

### Windowing

`segment_windows` gains `close_on_boundary=True`; rebuild passes `False` so
windows are purely size-based (boundaries still never split a segment).
Rebuild uses a budget-derived cap instead of `LIVE_WINDOW`:

```
cap = max(LIVE_WINDOW, int((LIVE_CONTEXT_TOKENS - LIVE_MIN_NUM_PREDICT
                            - REBUILD_RESERVE_TOKENS) * LIVE_PROMPT_CHARS_PER_TOKEN))
```

`REBUILD_RESERVE_TOKENS` covers the system prompt, the tools schema, the
working note (bounded by `LIVE_NOTE_MAX_CHARS`) and the per-window candidates.
With 65536 context and 3.0 chars/token the cap is >150k chars, so a normal
transcript is one window; the existing per-window `live_output_budget` check
remains the backstop. The exact reserve constant is the builder's call,
justified in the plan.

### History

- A rebuild keeps `history_seed=[]` (already true through
  `_history_messages_for_job`) **and** does not append window turns to
  `history` (`live_manager.py:4628` is skipped when rebuilding), so every
  window prompt is exactly: system prompt + working note + this window.
- Starting a rebuild clears the continuation cache for the transcription
  (`clear_note_history`), so a stale seed can never resurface later.

### Answer robustness

- The note call passes a `response_format` JSON grammar that matches what
  `parse_note_json` accepts, the same way reconstruction does. If the endpoint
  cannot combine tools with a grammar, the builder passes the grammar only on
  calls that carry no tools and keeps the strict parse on the rest - checked
  against the real `note_tools` list, and recorded in the plan.
- `_json_object` (`live_notes.py:1004-1027`) tolerates invalid backslash
  escapes by sanitising them before `json.loads`. Truncated JSON still fails
  and is still retried - truncation is a prompt-size problem, not a parsing
  one.

### Structure repair

In a rebuild, `_reformat_note` runs once, after the last window, not after
every window. Incremental jobs keep the per-window repair.

### Context honesty

The Ollama request body passes `num_ctx = MEM_LIVE_CONTEXT_TOKENS` in its
options, so the server's served context matches the budget the app computes
from - instead of trusting the server's `OLLAMA_CONTEXT_LENGTH`. For the
OpenAI-compatible endpoint (the large model), the app's budget stays
`MEM_LIVE_CONTEXT_TOKENS=65536`, matching the large model's 64k.

## What is left to the builder

- Exact reserve constant and where the packing helper lives (live_notes.py,
  dependency-light, next to `segment_windows`).
- Whether tools+grammar can be combined on the note endpoint; verify against
  the provider's behaviour, not the docs alone.
- Test layout: packing cases (fits in one, packs by size, never splits,
  boundary ignored on rebuild), no history carry, grammar present, tolerant
  parse, single re-format.
