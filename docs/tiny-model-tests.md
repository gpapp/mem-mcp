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
from the expanded coded sample are not directly comparable to those bars
(harder, different cases).

Earlier probe-by-probe narratives (2026-12-14/15 smoke and fictional runs)
were removed in the 2026-12-15 cleanup of this file; conclusions that still
matter are kept below, and the history remains in `task_history.md` and git.

## Protocol

- **Unique invented names only.** Test texts use made-up proper names
  (clients Vexholm Dynamics / Halloway Freight / Ostwick Textiles /
  Quillfeather Media (QM); projects Lantern Programme, Timberline
  Migration, Nightjar Deployment, Archive Renewal; people Maren Oskol,
  Jonas Perlmutter, Priya Nandakumar, Felix Aramovich; tools/places such
  as the Daymark calendar and the Fenwick office) — no real client,
  project, person, technology or place names, and no weekdays/months in
  the coded texts. People are also referred to by first name only in
  several people texts (noise: gold stays the full names given elsewhere;
  one first-name-only person, Tomasz, is deliberately not gold).
  `Speaker N` labels remain generic by design: they are
  labels, not names, and gold excludes them. A lint test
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

## Current run status

The full rerun (all 18 pulled chat models × vendor/`--fixed` ×
scope/keywords/people) was **stopped twice before completion on
2026-12-15 by instruction**. First after 8 models on the previous
labelled sample (`Organisation A`, `Person Alpha`, …); those partials
were discarded when the sample was renamed to the unique invented
names above. The relaunched run on the renamed sample was stopped
again at the Ministral-fixed boundary (12 of 18 models finished both
conditions, scope/keywords/people only), and those partials were
discarded too: the harness was then extended to **all seven roles**
with realistic corner cases — people_bind 12 (incl. no-match and
low-information abstention cases), search_rewrite 15 (incl.
filter-only, acronym and first-name-only queries), merge 10 (incl. a
conflicting-records case), live 7 (incl. a smalltalk-only case that
must leave the note unchanged and a garbled-ASR case). The sample now
carries renamed coded + legacy: scope 16, keywords 15, people 15,
people_bind 12, search_rewrite 15, merge 10, live 7 = 90 cases per
model-condition. A full rerun on this harness (18 models × vendor/
`--fixed` × all roles, think off) follows; results go in a single
table here (scope client/context/related, keyword invented share,
people recall/hallucinated, bind correct, rewrite echoes, merge
retention, live smalltalk leaks, vendor → fixed), updated in place.
Preliminary analysis of the discarded partials (chat record only, no
numbers kept) suggested no incumbent switch was justified: after the
`context_named_in_text` guard, the context gap to the best
challengers was ~1 case in 16.

Findings that remain valid independent of the stopped run are kept under
"Still open / cautions" below.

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
