# Tiny-model tests

Current-state record for small candidate chat models evaluated against the
incumbents (extraction `granite3.3:2b`, judgement `nemotron-3-nano:4b`;
embedder `nomic-embed-text` is not a chat candidate and must not change).
Measured live in the ollama container (Ollama 0.40.22 pinned) on a 4 GB
GTX 1650 shared with ASR at `OLLAMA_CONTEXT_LENGTH=16332`.

**The binding contract is the shipped prompt, not any smoke probe.**
`model_bench.py` lifts the production prompts (`_SCOPE_SYSTEM`,
`_EXTRACT_PREAMBLE`, `_KEYWORD_EXTRACT_TASK`, `_PEOPLE_EXTRACT_TASK`) and
scores against them; the scope classifier's `context_named_in_text` guard
(context must be named in the item and belong to the chosen client) is part
of that contract. Simplified probes are relative indicators only — a wrong
scope verdict is stamped permanent (`scopeCheckedSig`), a slow one is merely
slow. Legacy measured bars on the old sample: granite keywords 99.0%
precision / 0 invented, people F1 0.938; nemotron scope 0 nulls. Numbers
from the expanded coded sample below are not directly comparable to those
bars (harder, different cases).

Earlier probe-by-probe narratives (2026-12-14/15 smoke and fictional runs)
were removed in the 2026-12-15 cleanup of this file; conclusions that still
matter are kept below, and the history remains in `task_history.md` and git.

## Protocol

- **Coded entities only.** Test texts use generic labels (`Organisation A`,
  `Initiative One`, `Person Alpha`, `Speaker 1`, generic technology/place
  descriptions) — no real client, project, person, technology or place
  names, and no weekdays/months in the coded texts. A lint test
  (`CodedCasesTests`) bans known real/fictional names and unapproved
  capitalised tokens in the coded cases.
- **Level grounds.** Every model gets identical prompts, `num_ctx=16332`,
  `think: False` (production mode), one resident at a time with an unload
  between models, and all pulled models are left in place afterwards.
- **Two conditions.** Vendor-card sampling (default) versus `--fixed`
  (temperature 0.0 / top_p 1.0 / repeat_penalty 1.0 plus Ollama JSON-schema
  `format` for scope/keywords/people). The harness `--fixed` repeat penalty
  1.0 deliberately differs from production extraction's 1.15, which exists
  because greedy granite loops to a repeat-abort without it
  (`common.py` EXTRACT_SAMPLING).
- Case complexity is tiered from log aggregates (median real diary entry
  ~67 words, long tail into thousands): short / medium / long / XL transcript.

## Harness state

`mem-mcp/model_bench.py`:

- Expanded roles: **scope 16** (4 legacy + 12 coded: explicit, client-only,
  project-only, neither, end-customer header trap, second-subject
  `related`, comparison mention, ruled-out project, self-declared
  abbreviation, other-org's project, buried evidence, attendance trap),
  **keywords 15** (short ×3, medium ×6, long ×3, XL transcript ×1),
  **people 15** (short ×4, medium ×5, long ×4, XL ×1; gold covers
  referenced-but-absent people, parenthetical-role stripping, speaker-label
  traps, and a no-people case). Other roles (people_bind, search_rewrite,
  merge, live) unchanged.
- Scope scoring resolves client/context against each case's own client list
  (coded cases use `CODED_CLIENTS`) and scores `related` (resolved against
  stored client names; projects/phrases/chosen client never count).
- Keywords scoring: invented share (returned terms sharing no token with
  the source) and >3-word term count. People scoring: recall, hallucinated
  names, speaker-label and parenthetical flags.
- `--fixed` mode + `schema_for_role()` pinned by `FixedPipelineTests`;
  coded sample pinned by `CodedCasesTests`.

## Current run results

Full rerun of all 18 pulled chat models × vendor/`--fixed` ×
scope/keywords/people (46 calls per model-condition), started 2026-12-15
08:49, results in `/tmp/opencode/bench_big/<condition>/<slug>/bench.json`
(persisted per call). **Table below is partial — 8 of 18 models complete at
the time of writing** (granite4:micro both conditions included; the rest
were still running). Scope is client/context/related correct out of 16
(coded-only context in parentheses where it differs materially is omitted;
full per-case scores are in the bench.json files). Keywords = mean invented
share over 15. People = mean recall over the cases with named gold, and
total hallucinated names over 15.

| Model | Scope vendor → fixed | Kw invented vendor → fixed | People recall vendor → fixed (hallucinated) |
|---|---|---|---|
| granite3.3:2b (incumbent extraction) | 12/8/13 → 12/8/13 | 0.02 → 0.03 | 0.82 → 0.82 (1 → 5) |
| nemotron-3-nano:4b (incumbent judgement) | 14/11/9 → 14/10/11 | 0.07 → 0.03 | 0.12 → 0.02 (0 → 0) |
| phi4-mini | 13/11/10 → 13/11/10 | 0.00 → 0.00 | 0.02 → 0.07 (0 → 0) |
| qwen3.5:4b | 14/12/9 → 14/12/9 | 0.04 → 0.05 | 0.29 → 0.29 (0 → 0) |
| qwen3.5:2b-q4_K_M | 14/14/12 → 14/14/12 | 0.11 → 0.07 | 0.63 → 0.86 (1 → 0) |
| gemma3:4b-it-q4_K_M | 13/9/14 → 13/9/15 | 0.02 → 0.02 | 0.95 → 0.95 (0 → 1) |
| batiai/gemma4-e2b:q4 | 13/13/14 → 13/13/13 | 0.01 → 0.01 | 0.93 → 0.93 (0 → 0) |
| granite4:micro | 14/12/3 → 14/12/2 | 0.02 → 0.02 | 0.52 → 0.45 (6 → 12) |

Remaining models (granite-4.2-3b, Gemma-4 QAT, LFM2.5-2.6B, Ministral-3-3B,
SmolLM3-3B, LFM2.5-1.2B-Instruct, LFM2-2.6B, Falcon-H1-1.5B, Tiny Aya,
Nanbeige) are appended to this table when their runs complete; this section
is updated in place, not by adding new run narratives.

### Findings so far (still valid)

- On shipped prompts every completed model is far better than on the
  simplified probes: client 12–14/16 across the board. Context (8–14/16)
  and `related` are the weak axes — for granite4:micro `related` is broken
  in both conditions (2–3/16), and coded-case context is the hardest part
  for the incumbents too (granite3.3:2b 6/12 coded context). The
  `context_named_in_text` guard stays essential under every sampling regime.
- `--fixed` (greedy + schema) changes semantics little on shipped prompts:
  most models are identical or ±1 case. Schema `format`'s value is
  structural (it eliminates fences, wrong types, omitted keys and
  key-keyed objects — verified on the simplified probes), not accuracy.
  Exceptions above: nemotron people recall drops under fixed; qwen3.5:2b
  people recall and keyword invention improve under fixed.
- People recall is the widest discriminator (0.02–0.95 completed so far);
  keyword invention is low for most (worst completed: qwen3.5:2b vendor
  0.11). No completed model dominates the incumbents on their own roles.

## Still open / cautions

- **Production schema adoption is an open decision.** `common.py` still
  sends no `format`. Caution from the simplified parity run (isolated by
  variable): the schema GBNF grammar itself makes `nanbeige4.2-3b` fail
  sampler initialization on Ollama 0.40.22 (same request without schema
  works), so any production adoption needs a no-format fallback/retry.
  Schema constrains type, not membership — invented strings remain
  type-valid, so the guard above stays load-bearing either way.
- **Retired candidates** (conclusions only; numbers from the current table
  when their rows complete): Nanbeige4.2-3B — 6.2 GB resident at ~6 tok/s
  plus think leakage, and broken by schema sampling. Tiny Aya Global —
  scope discipline failures and derived/snake_case keywords. Neither is a
  swap for any role.
- No incumbent changes from this run so far. Any future role discussion for
  any model still requires its `model_bench.py` numbers per role — now
  this table — plus the guard contract.
