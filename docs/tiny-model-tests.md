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
  between models, and all pulled models are left in place afterwards (one exception: the E4B build below, deleted same-day).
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
  **keywords 15** (13 coded: short ×3, medium ×6, long ×3, XL transcript ×1; +2 legacy),
  **people 15** (14 coded: short ×4, medium ×5, long ×4, XL ×1; +1 legacy; gold covers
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

## Full all-roles rerun results (2026-12-15)

Completed 2026-12-15 (started 10:35:05, finished 13:16:55): all 18 pulled
chat models × vendor-card sampling and `--fixed` × all seven bench roles,
`think: False`, `num_ctx` 16332, one resident at a time, `bench.json`
persisted after every call (3,240 calls). The two earlier stopped runs
(scope/keywords/people only, on the previous labelled sample and then the
renamed sample) were discarded; their preliminary chat-only reading —
no switch justified, post-guard context gap ~1/16 — is what this table
was checked against. Scope context is shown post-guard: a context the
model invented for a project the item never names counts as correct here,
because production's `context_named_in_text` drops it to null (substring
approximation against the item text). Raw context counts are ~2–5 lower
for the incumbents (granite 9, nemotron 9–10 of 16) and 1–2 lower for most
guard-15 challengers (gemma3:4b exception: 10 raw vs 15 guard, both
conditions).

| Model | Cond | Scope client/ctx-guard/related (of 16) | Kw invented share (total) | People recall (miss/hall) | Bind (of 12) | Rewrite echo/filter-echo | Merge ret_min mean (worst) | Live smalltalk | Errors/empty |
|---|---|---|---|---|---|---|---|---|---|
| granite3.3:2b (extraction incumbent) | vendor | 11/13/12 | 0.030 (5) | 0.93 (1/2) | 1 | 3/0 | 0.72 (0.58) | 3 | 0/0 |
| granite3.3:2b (extraction incumbent) | fixed | 11/13/12 | 0.026 (5) | 0.92† (1/9) | 1 | 3/0 | 0.72 (0.58) | 5 | 0/0 |
| nemotron-3-nano:4b (judgement incumbent) | vendor | 12/13/12 | 0.047 (7) | 0.81 (9/0) | 4 | 3/0 | 0.74 (0.52) | 0 | 0/0 |
| nemotron-3-nano:4b (judgement incumbent) | fixed | 14/14/12 | 0.027 (4) | 0.88 (5/1) | 6 | 3/0 | 0.80 (0.55) | 0 | 0/0 |
| phi4-mini | vendor | 12/13/11 | 0.000 (0) | 0.79 (8/0) | 10 | 4/0 | 0.68 (0.50) | 1 | 0/0 |
| phi4-mini | fixed | 12/13/11 | 0.013 (2) | 0.89 (2/1) | 10 | 4/0 | 0.68 (0.50) | 6 | 0/0 |
| qwen3.5:4b | vendor | 15/15/12 | 0.055 (6) | 0.90 (3/2) | 10 | 4/0 | 0.73 (0.50) | 1 | 0/0 |
| qwen3.5:4b | fixed | 15/15/12 | 0.038 (4) | 1.00 (0/1) | 10 | 4/0 | 0.73 (0.50) | 1 | 0/0 |
| qwen3.5:2b-q4_K_M | vendor | 14/14/13 | 0.099 (10) | 0.86 (7/1) | 9 | 1/1 | 0.74 (0.41) | 0 | 0/0 |
| qwen3.5:2b-q4_K_M | fixed | 14/14/13 | 0.047 (5) | 1.00 (0/4) | 9 | 1/1 | 0.74 (0.41) | 4 | 0/0 |
| gemma3:4b-it-q4_K_M | vendor | 13/15/15 | 0.023 (3) | 0.95 (4/1) | 5 | 4/0 | 0.76 (0.50) | 0 | 0/0 |
| gemma3:4b-it-q4_K_M | fixed | 13/15/14 | 0.016 (2) | 0.95 (4/1) | 6 | 4/0 | 0.75 (0.50) | 0 | 0/0 |
| batiai/gemma4-e2b:q4 | vendor | 15/15/11 | 0.000 (0) | 1.00 (0/1) | 9 | 4/0 | 0.79 (0.50) | 0 | 0/0 |
| batiai/gemma4-e2b:q4 | fixed | 15/15/12 | 0.000 (0) | 1.00 (0/1) | 10 | 4/0 | 0.79 (0.50) | 0 | 0/0 |
| granite4:micro | vendor | 12/14/4 | 0.000 (0) | 0.89 (6/1) | 9 | 3/3 | 0.66 (0.50) | 0 | 0/0 |
| granite4:micro | fixed | 12/14/4 | 0.000 (0) | 0.95 (4/1) | 9 | 3/3 | 0.66 (0.50) | 1 | 0/0 |
| granite-4.2-3b-GGUF:Q4_K_M | vendor | 15/15/13 | 0.023 (2) | 0.93 (1/0) | 1 | 4/3 | 0.80† (0.61) | 0 | 0/0 |
| granite-4.2-3b-GGUF:Q4_K_M | fixed | 15/15/13 | 0.023 (3) | 0.93 (1/0) | 0 | 3/3 | 0.73 (0.55) | 0 | 0/0 |
| gemma-4-E2B-it-qat-q4_0 (official) | vendor | 14/15/9 | 0.013 (2) | 1.00 (0/1) | 11 | 3/3 | 0.80 (0.70) | 0 | 0/0 |
| gemma-4-E2B-it-qat-q4_0 (official) | fixed | 14/15/12 | 0.007 (1) | 1.00 (0/1) | 11 | 4/1 | 0.81 (0.71) | 0 | 0/0 |
| LFM2.5-2.6B-GGUF:Q4_K_M | vendor | 0/0/0 | 0.000 (0) | 1.00† (0/0) | 2 | 0/0 | 0.81 (0.50) | 1 | 0/66 |
| LFM2.5-2.6B-GGUF:Q4_K_M | fixed | 0/0/0 | 0.000 (0) | 1.00† (0/0) | 2 | 0/0 | 0.86 (0.77) | 0 | 0/67 |
| Ministral-3-3B:Q4_K_M | vendor | 13/15/15 | 0.010 (1) | 0.50 (16/0) | 9 | 3/3 | 0.68 (0.58) | 0 | 0/0 |
| Ministral-3-3B:Q4_K_M | fixed | 13/15/15 | 0.013 (2) | 1.00 (0/0) | 9 | 3/3 | 0.68 (0.58) | 0 | 0/0 |
| SmolLM3-3B:Q4_K_M | vendor | 14/14/15 | 0.015 (2) | 0.62† (9/0) | 9 | 4/0 | 0.87 (0.50) | 0 | 0/0 |
| SmolLM3-3B:Q4_K_M | fixed | 14/14/15 | 0.053 (10) | 0.83 (8/5) | 9 | 4/0 | 0.87 (0.50) | 2 | 0/0 |
| LFM2.5-1.2B-Instruct:Q4_K_M | vendor | 12/13/2 | 0.393 (39) | 0.95 (4/4) | 0 | 1/1 | 0.58 (0.30) | 6 | 0/0 |
| LFM2.5-1.2B-Instruct:Q4_K_M | fixed | 12/13/1 | 0.223 (34) | 0.93 (1/6) | 3 | 1/0 | 0.62 (0.46) | 6 | 0/0 |
| LFM2-2.6B-GGUF:Q4_K_M | vendor | 13/13/4 | 0.056 (6) | 0.64 (14/1) | 7 | 3/1 | 0.66 (0.48) | 1 | 0/0 |
| LFM2-2.6B-GGUF:Q4_K_M | fixed | 14/15/3 | 0.043 (5) | 0.80 (8/1) | 8 | 4/1 | 0.68 (0.54) | 2 | 0/0 |
| Falcon-H1-1.5B-Deep:Q4_K_M | vendor | 14/14/10 | 0.000 (0) | 1.00 (0/1) | 9 | 3/2 | 0.82 (0.57) | 2 | 0/0 |
| Falcon-H1-1.5B-Deep:Q4_K_M | fixed | 14/14/10 | 0.007 (1) | 1.00 (0/1) | 9 | 3/2 | 0.82 (0.57) | 3 | 0/0 |
| Tiny Aya Global (NeonIH) | vendor | 12/14/10 | 0.016 (2) | 0.92 (5/1) | 8 | 3/0 | 0.68 (0.50) | 1 | 0/0 |
| Tiny Aya Global (NeonIH) | fixed | 12/13/11 | 0.021 (3) | 1.00 (0/1) | 8 | 3/0 | 0.68 (0.50) | 4 | 0/0 |
| Nanbeige4.2-3b | vendor | 15/15/11 | 0.013 (1) | 0.98 (1/1) | 11 | 4/0 | 0.79 (0.67) | 6 | 0/0 |
| Nanbeige4.2-3b | fixed | 0/0/0 | 0.000 (0) | 0.00 (0/0) | 11 | 4/0 | 0.82 (0.71) | 8 | 46/46 |
† People recall is the mean over scored cases with non-empty gold (n=14 per row unless noted); unscored (empty or unparseable) answers are excluded from the mean and from the miss/hallucinated totals. Exceptions: granite3.3:2b fixed n=13 (1 unscored, gold 2; over all 14 gold cases with unscored = 0 it reads 0.86, missed 3); LFM2.5-2.6B-GGUF n=4 vendor / n=5 fixed (11/10 empty unscored; over all 14: 0.29/0.36); SmolLM3-3B vendor n=6 (9 unscored, gold 20; over all 14: 0.27, missed 29); Nanbeige4.2-3b fixed n=0 (all 15 error, shown 0.00). † Merge mean/worst for granite-4.2-3b vendor are over 9 scored runs (1 unscored); over 10 with unscored = 0 they are 0.72 (0.00).

**Reading of the table.**

- **No incumbent change is justified.** The strongest challengers are
  close on scope but each carries a role-level defect the incumbents do
  not share across the board: granite-4.2-3b is the best scope+keywords
  row (fixed: 15/15/13, kw 0.023, people 0.93 with 0 hallucinated) but
  its people_bind collapses (1/12 vendor, 0/12 fixed — the same shape
  failure as the granite3.3 incumbent's 1/12 both conditions);
  batiai/gemma4-e2b is disciplined everywhere (kw 0 invented, people
  1.00 both, bind 9→10) but trails on merge retention (0.79 mean, worst
  0.50) and is the same family that missed the client outright on the
  simplified fictional probe; the official Gemma-4 QAT build has the
  joint-best bind (11/12 in both conditions) and best merge worst-case
  among non-degenerate rows (0.70–0.71) with clean people (1.00, 0 missed) — the most complete challenger, held
  back mainly by scope related (9–12/16) and the schema-adoption
  question below. Post-guard context: incumbents 13–14/16, best
  challengers 15/16 — a 1–2 case gap on 16 cases.
- **`--fixed` ≈ vendor overall, with named exceptions.** Schema+greedy
  mainly changes structure, as before. Notable same-model swings:
  Ministral people recall 0.50→1.00 (16 missed → 0); nemotron client
  12→14, people 0.81→0.88, bind 4→6; granite3.3 people hallucination
  2→9 under fixed (leaked prompt-example names); phi4-mini keywords
  0→2 invented and live smalltalk 1→6; SmolLM3 keywords 0.015→0.053
  with hallucination 0→5. Greedy+schema is not uniformly safer.
- **Bind is the incumbents' weakest shipped role.** granite3.3 scores
  1/12 in both conditions (malformed bind answers, 0 wrong binds — it
  abstains/breaks shape rather than misbinding); nemotron 4→6/12.
  phi4-mini, both qwen3.5 sizes and batiai score 9–10/12; QAT and
  Nanbeige 11/12. Any future extraction/judgement swap must be scoped
  per role, not per model.
- **LFM2.5-2.6B fails on shipped token caps:** its always-think GGUF
  template burns the per-case `num_predict` budget before any visible
  content, returning empty answers for 66/90 (vendor) and 67/90 (fixed)
  calls — every scope, keywords and search_rewrite call empty. Its
  merge answers are non-empty (retention 0.81/0.86) and its table people
  recall (1.00 / 1.00) is computed over only 4/5 scored answers (11/10
  empty/unscored); over all 14 gold cases it would be 0.29/0.36;
  treat the row as a failure except for that merge note.
- **Nanbeige under `--fixed` reproduces the sampler-init failure on
  shipped prompts:** all 46 schema-role calls error
  (`Failed to initialize samplers`), the 44 unstructured-role calls run
  (bind 11/12, merge 0.82). Vendor-condition Nanbeige scope is strong
  (15/15/11) but residency/speed (~6.2 GB from the model inventory, ~4–5 tok/s
  mean answer-token rate in this bench, think leakage)
  remain disqualifying.
- **Related discipline** is the weakest scope slot everywhere
  (granite4:micro 4/16 both conditions; LFM2.5-1.2B 2→1; Tiny Aya
  fixed context 8 raw/13 guard). Live smalltalk: nemotron 0/0 and
  QAT/batiai/granite-4.2/Ministral 0 both conditions; incumbents'
  granite leaks 3→5.
- LFM2.5-1.2B-Instruct has the worst keyword invention (0.39 vendor,
  0.22 fixed; 39/34 invented terms).

Raw tables: `bench.json` per model-condition under
`/tmp/opencode/bench_big/` (session-local, not committed).

## Still open / cautions

- **Production schema adoption: done, with the fallback the caution
  demanded.** `common.py` now sends `format` for scope, keywords, people
  and people_bind (schemas in `migrate_client_context.py` /
  `diary_manager.py`), and `get_llm_response` retries exactly once without
  the schema on an HTTP error after logging a WARNING — the measured
  Nanbeige sampler-init failure (schema GBNF alone, Ollama 0.40.22) is
  exactly what the fallback absorbs. Schema constrains type, not
  membership — invented strings remain type-valid, so
  `context_named_in_text` stays load-bearing either way. The bench
  harness's `--fixed` mode mirrors this (its `people_bind` schema now
  matches production's).
- **Retired candidates** (conclusions only; numbers from the table above):
  Nanbeige4.2-3B — 6.2 GB resident at ~4–5 tok/s (bench answer-token rate)
  plus think leakage, and broken by schema sampling. Tiny Aya Global —
  scope discipline failures and derived/snake_case keywords. Neither is a
  swap for any role.
- No incumbent changes from this run. Any future role discussion for
  any model still requires its `model_bench.py` numbers per role — now
  this table — plus the guard contract.

## Shadow trial (step 3, 2026-12-15): offline replay only

The most complete challenger from the full rerun is Gemma-4 QAT
(`hf.co/google/gemma-4-E2B-it-qat-q4_0-gguf`): scope 14/15g/12, keywords
0.007-0.013 invented, people 1.00 with 0 missed, bind 11/12, merge
worst-case 0.70 — but the post-guard context gap over nemotron is 1 case
in 16, which does not justify a swap on bench evidence alone. A
challenger therefore needs real-traffic evidence (the offline replay
below); the 50+-case scope expansion considered instead was dropped.
An in-prod log-only shadow (`MEM_SHADOW_SCOPE_MODEL`, wired in 46ca497)
was removed the same day at the operator's choice: production scope
classification must not load a second model. `MEM_SHADOW_SCOPE_MODEL`
no longer exists in code, `.env.example` or compose, and
`test_matching_regressions.ScopeFormatWiringTests` pins its absence.

Offline replay supersedes the live shadow for the promotion decision
(2026-12-15, later): logs alone cannot replay earlier classifications —
`[scope_backfill]` lines are sparse warnings carrying neither item text
nor complete verdicts, and `diary_save_entry` stats lines log
`content=''`. The stamped scope links in the vault are the authoritative
earlier classifications. A read-only extraction (Neo4j queries inside the
mem-mcp container, nothing written) yielded 1,108 items with texts and
per-user client lists; a stratified sample of 36 (16 client+context, 16
client-only, all 4 stamped-generic; 18 of them manually stamped) was
replayed through the production `classify_scope_full` lifted verbatim —
identical prompt, windows, schema `format` and `think=false`, only the
model swapped. Both models answered ok on 36/36. Agreement: pair 30/36,
client 33/36, related only 23/36. Against the stamp on the non-manual
subset both score pair 12/18 (client 15/18 primary vs 16/18 shadow);
context reproduction over all 36 items (where stamped, n=16) is 12/16 for
each — on the non-manual subset only n=7 carry a stamped context (primary
4/7, shadow 5/7; manual subset n=9: primary 8/9, shadow 7/9) — and on the 6 pair
disagreements the stamp sides with primary twice, shadow once, neither
thrice. Both models also assign a client to all 4 stamped-generic items
(primary included — those stamps likely predate the current client list
or came from the fast path). Shadow latency was ~2.0s/item vs primary
~6.1s. Verdict: parity, no promotion evidence — the challenger earns
nothing on real items yet, and the in-prod shadow was removed (above):
offline replay is the trial mechanism. Replay scripts and results
(names included) stay local under `/tmp/opencode/shadow_*`.

Bind diagnosis behind step 2 (same date): the production people binder
is the judgement model, not granite (granite's 1/12 bench bind was never
a production signal). Nemotron's bench bind failures were mostly the
*right* candidate id with confidence 0.0 or >1, discarded by the 0.8
gate — the system prompt's example literally showed `"confidence":0.0`.
Fixed example (0.9 + same-person instruction) plus
`PEOPLE_BIND_JSON_SCHEMA`: live probe on 11 coded cases went 8/11 ->
9/11 -> 10/11 accepted-correct. Its one remaining-style failure is a
no-match case confidently bound at exactly 0.9 under the fixed prompt;
the 0.8 gate and candidate-membership check stay as the defence.

## Extraction replay on real diary texts (2026-12-15)

The extraction counterpart of the scope replay above: does Gemma-4 QAT
beat granite3.3:2b on real texts the way it did on the coded bench?
Method mirrors the scope replay — read-only Neo4j extraction (650 diary
entries, 632 keyword-stamped), stratified sample of 32 stamped entries
(12 short / 12 medium / 8 long; 43 windows total), production
`extract_diary_signals` lifted verbatim (same windows, preamble, tasks,
schema `format`, extraction sampling and degenerate-retry; only the
model swapped). Both models: 86 calls, 0 errors, 0 schema fallbacks.
Scripts and results (real names) stay local under
`/tmp/opencode/extract_*`.

Two stamp caveats govern the reading. Keyword stamps are the incumbent
granite's own save-time outputs (pre-schema vintage), so stamp-overlap
favours granite — and granite itself only re-matches them at micro
precision 0.42, so the stamps are noisy evidence. People stamps are
MENTIONS links, i.e. extracted names that resolved to an existing
People fact, not raw extraction output — precision against that stamp
is meaningless (both models return well over twice the linked-name
count: granite 262 vs 123 linked ≈2.1x, QAT 324 vs 123 ≈2.6x); recall
against it is the usable signal. Intrinsic checks (no-token-overlap
keywords, not-in-text names) are stamp-free.

| Metric (32 items) | granite3.3:2b | Gemma-4 QAT |
|---|---|---|
| Speed mean s/item (short/med/long) | 8.78 (4.1/6.1/19.7) | 6.45 (3.8/4.7/13.1) |
| Resident (`/api/ps`) | 2.34 GB | 1.53 GB |
| Keywords vs stamp micro P/R (tp/got/want) | 0.42/0.47 (174/418/371) | 0.31/0.41 (152/492/371) |
| Keywords invented (no token overlap) | 3/418 | 3/492 |
| People vs linked stamp micro R (tp/want) | 0.72 (89/123) | 0.79 (97/123) |
| People not-in-text (proxy hallucination) | 5/262 | 5/324 |

Model-vs-model: keyword sets never identical (mean Jaccard 0.29 —
term choice is genuinely variable), people sets identical on 5/32.

**Verdict: keep granite3.3:2b on extraction.** QAT is ~1.4x faster
with a smaller footprint and recovers slightly more linked people,
but returns more keywords with lower stamp overlap and no fewer
intrinsic inventions — mixed accuracy, unlike its coded-bench
dominance. Not a swap on this evidence; any judgement-side
consideration of QAT (scope side) is unaffected. Revisit only if keyword quality becomes
a concern, and then with fresher stamps (post-schema re-saves).

## Gemma-family extraction replay (2026-12-15, follow-up)

Same protocol and identical 32-entry sample as the extraction replay
above, for the other pulled Gemmas — `batiai/gemma4-e2b:q4` and
`gemma3:4b-it-q4_K_M` — production sampling for all. All four models
recomputed with one aggregation script (the previous section's
proxy counts have been corrected to these unified values). 0 errors
for every model.

| | granite3.3:2b | Gemma-4 QAT | batiai/gemma4-e2b:q4 | gemma3:4b-it-q4_K_M |
|---|---|---|---|---|
| Mean s/item (short/med/long) | 8.78 (4.1/6.1/19.7) | 6.45 (3.8/4.7/13.1) | 5.45 (5.4/3.2/8.9) | 27.26 (15.3/20.6/55.1) |
| Resident | 2.34GB all-VRAM | 1.53GB | 1.60GB | 2.94GB, 1.82GB VRAM (spills) |
| Keywords P/R (hits/returned of 371) | .42/.47 (174/418) | .31/.41 (152/492) | .34/.39 (145/422) | .24/.39 (143/599) |
| Invented (no token overlap) | 3 | 3 | 3 | 20 |
| People recall (of 123 linked) | 89 | 97 | 98 | 88 |
| People not-in-text proxy | 5/262 | 5/324 | 4/327 | 4/288 |

**No Gemma beats granite on real-text keywords.** Both E2B Gemmas
beat it on people recall and speed at a smaller footprint, but
return more terms with fewer stamp hits — the coded bench's
invented-share edge measures term *validity*, not term *selection*
against real stamps. gemma3:4b is poor on every axis: it hits
the 20-per-item keyword cap on 23/32 items (599 terms; per-item
range 6–20), invents 20, and
runs 3–5x slower with GPU spill. Extraction incumbent unchanged.

E4B note: `hf.co/google/gemma-4-E4B-it-qat-q4_0-gguf` (6.1GB) was
pulled during this follow-up and deleted the same day at operator
instruction, before any replay — an explicit exception to the
leave-pulled practice. If a specific more advanced model was meant
beyond the three Gemmas tested here, name it and this replay reruns
for it.


## Judged keyword quality (subagent, 2026-12-15)

Counting stamp-overlap rewards the incumbent for matching its own
old output. To judge actual usefulness, a subagent read the same 32
replay entry texts and scored each model's keyword list 1-5 on
relevance, specificity, coverage, redundancy, plus flags
(invented/wrong-topic, generic filler, duplicates, missed central
topic). Scores are against the TEXT, not the stamp; stamp-overlap
numbers are shown only for comparison. Detail (per-item scores) is
local-only in /tmp/opencode/kw_quality_judged.json; no entry content
was copied into the repo. The 4 longest entries were re-judged;
all scores stable.

| Model | Overall | Relevance | Specificity | Coverage | Redundancy | Inv | Filler | Dup | Missed | Stamp P/R |
|---|---|---|---|---|---|---|---|---|---|---|
| Gemma-4 QAT official | **4.00** | 4.63 | 3.97 | 4.75 | 3.28 | 7 | 1 | 13 | 2 | .31/.41 |
| batiai/gemma4-e2b:q4 | 3.91 | 4.63 | 3.78 | 4.38 | 3.59 | 3 | 5 | 9 | 1 | .34/.39 |
| granite3.3:2b (incumbent) | 3.75 | 4.50 | 3.72 | 4.19 | 3.59 | 2 | 8 | 10 | 4 | .42/.47 |
| gemma3:4b-it-q4_K_M | 3.38 | 3.81 | 2.94 | 4.38 | 2.91 | 15 | 13 | 6 | 2 | .24/.39 |

**Judgement reverses the counting order at the top:** QAT >
batiai > incumbent > gemma3. The incumbent's stamp lead is an
artefact (stamps are its own earlier outputs); overlap cannot see
duplicate phrasings, distorted spellings, or name-heavy lists.
Common failure modes: granite loads attendee names over topic
terms and drops whole sub-topics on long entries; QAT restates
the same concept in overlapping phrasings (13 dup flags) and
occasionally distorts spellings; batiai is cleanest but sometimes
too thin on decision detail; gemma3 fragments terms and invents
wrong-topic terms. **Extraction stays granite3.3:2b for now** —
the judged gap to QAT is 0.25 on a 5-point scale with QAT's
redundancy/spelling faults, and the people-recall edge belongs to
the Gemmas while keyword selection is a wash under judgement.
Re-run this judged comparison on post-schema stamps before any
extraction swap.
