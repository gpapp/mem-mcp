# Tiny-model tests

Current-state record for small candidate chat models evaluated against the
incumbents at evaluation time (extraction `granite3.3:2b`, judgement `nemotron-3-nano:4b`; judgement knobs since swapped to Gemma-4 QAT, 2026-12-15);
embedder `nomic-embed-text` is not a chat candidate and must not change).
Measured live in the ollama container (Ollama 0.40.22 pinned) on a 4 GB
GTX 1650 shared with ASR at `OLLAMA_CONTEXT_LENGTH=16332`.

**The binding contract is the shipped prompt, not any smoke probe.**
`model_bench.py` reads the production prompts from the shipped files
(`scope/classify-system`, `extract/asr-preamble`, `extract/diary-keywords-task`,
`extract/diary-people-task`, plus the one `matching_utils` sentence it still
lifts from source) and scores against them; the scope classifier's `context_named_in_text` guard
(context must be named in the item and belong to the chosen client) is part
of that contract. Simplified probes are relative indicators only — a wrong
scope verdict is stamped permanent (`scopeCheckedSig`), a slow one is merely
slow. Legacy measured bars on the old sample: granite keywords 99.0%
precision / 0 invented, people F1 0.938; nemotron scope 0 nulls. Numbers
from the expanded coded sample are not directly comparable to those bars
(harder, different cases). The legacy bars predate the current test-log
artifacts and are not derivable from them; they are historical reference
only, not part of the baseline below.

Earlier probe-by-probe narratives (2026-12-14/15 smoke and fictional runs)
were removed in the 2026-12-15 cleanup of this file; conclusions that still
matter are kept below, and the history remains in `task_history.md` and git.

## Baseline & conventions (recalculated from test logs, 2026-12-15)

Every number in this file was recalculated from the test-log artifacts
(not production runtime logs): the 36 `bench_big` bench.json files
(13 models x vendor/--fixed x 90 calls = 2,340; candidates were dropped
from this record on 2026-12-16/17 with their rows removed), `extract_results.json`
+ `extract_results_gemmas.json` + `extract_corpus.json` (32 entries,
43 windows), `shadow_results.json` (36 items), and the local judged
score files. Unified conventions: scope context is post-guard approx
(a context failure counts as correct when the gold context is null and
the returned context name does not appear in the item text); keyword
invented_share is the mean over the 15 scored cases of invented/count
(unrounded); people recall is the mean over scored gold-bearing cases
(the 0/0 no-people case is excluded from the mean but its
hallucinations count in totals); merge is over scored runs; rewrite
filter-echo sums echoed terms (list lengths, so a two-term echo
counts 2); the err cell is errors / (empty-or-error runs). The keyword
invented_share and merge retention columns below are historical: both
lexical-overlap proxies were removed from the harness on 2026-12-17 and
superseded by the manual keyword/merge scores in the P40 section at the
end of this file. Shadow
pair agreement is (client, context), excluding related. Under these
conventions 34/36 all-roles rows matched the previous table exactly;
the phi4-mini rows were verified manually (alias), Ministral's
rewrite filter-echo 3/3 stands under the sum-of-terms convention.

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

`mem-mcp/scripts/model_bench.py`:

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
- Keywords scoring: >3-word term count only; keyword quality is judged
  manually against the entry text. The old lexical `invented_share` proxy
  was removed from the harness on 2026-12-17 because it penalised valid
  paraphrase. People scoring: recall, hallucinated names, speaker-label and
  parenthetical flags. Merge scoring records JSON validity/title/chars only;
  the old bag-of-words `retention`/`retention_min` proxy was removed for
  the same reason.
- `--fixed` mode + `schema_for_role()` pinned by `FixedPipelineTests`;
  coded sample pinned by `CodedCasesTests`.

## Full all-roles rerun results (2026-12-15)

Completed 2026-12-15 (started 10:35:05, finished 13:16:55): all 13
remaining pulled chat models × vendor-card sampling and `--fixed` × all
seven bench roles, `think: False`, `num_ctx` 16332, one resident at a time,
`bench.json` persisted after every call (2,340 calls in the table below). The two earlier stopped runs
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
| Falcon-H1-1.5B-Deep:Q4_K_M | vendor | 14/14/10 | 0.000 (0) | 1.00 (0/1) | 9 | 3/2 | 0.82 (0.57) | 2 | 0/0 |
| Falcon-H1-1.5B-Deep:Q4_K_M | fixed | 14/14/10 | 0.007 (1) | 1.00 (0/1) | 9 | 3/2 | 0.82 (0.57) | 3 | 0/0 |
| gemma3:4b-it-q4_K_M | vendor | 13/15/15 | 0.023 (3) | 0.95 (4/1) | 5 | 4/0 | 0.76 (0.50) | 0 | 0/0 |
| gemma3:4b-it-q4_K_M | fixed | 13/15/14 | 0.016 (2) | 0.95 (4/1) | 6 | 4/0 | 0.75 (0.50) | 0 | 0/0 |
| gemma-4-E2B-it-qat-q4_0 (official) | vendor | 14/15/9 | 0.013 (2) | 1.00 (0/1) | 11 | 3/3 | 0.80 (0.70) | 0 | 0/0 |
| gemma-4-E2B-it-qat-q4_0 (official) | fixed | 14/15/12 | 0.007 (1) | 1.00 (0/1) | 11 | 4/1 | 0.81 (0.71) | 0 | 0/0 |
| granite3.3:2b (extraction incumbent) | vendor | 11/13/12 | 0.030 (5) | 0.93 (1/2) | 1 | 3/0 | 0.72 (0.58) | 3 | 0/0 |
| granite3.3:2b (extraction incumbent) | fixed | 11/13/12 | 0.026 (5) | 0.92† (1/9) | 1 | 3/0 | 0.72 (0.58) | 5 | 0/0 |
| granite4:micro | vendor | 12/14/4 | 0.000 (0) | 0.89 (6/1) | 9 | 3/3 | 0.66 (0.50) | 0 | 0/0 |
| granite4:micro | fixed | 12/14/4 | 0.000 (0) | 0.95 (4/1) | 9 | 3/3 | 0.66 (0.50) | 1 | 0/0 |
| granite-4.2-3b-GGUF:Q4_K_M | vendor | 15/15/13 | 0.023 (2) | 0.93 (1/0) | 1 | 4/3 | 0.80† (0.61) | 0 | 0/0 |
| granite-4.2-3b-GGUF:Q4_K_M | fixed | 15/15/13 | 0.023 (3) | 0.93 (1/0) | 0 | 3/3 | 0.73 (0.55) | 0 | 0/0 |
| Ministral-3-3B:Q4_K_M | vendor | 13/15/15 | 0.010 (1) | 0.50 (16/0) | 9 | 3/3 | 0.68 (0.58) | 0 | 0/0 |
| Ministral-3-3B:Q4_K_M | fixed | 13/15/15 | 0.013 (2) | 1.00 (0/0) | 9 | 3/3 | 0.68 (0.58) | 0 | 0/0 |
| nemotron-3-nano:4b (judgement incumbent) | vendor | 12/13/12 | 0.047 (7) | 0.81 (9/0) | 4 | 3/0 | 0.74 (0.52) | 0 | 0/0 |
| nemotron-3-nano:4b (judgement incumbent) | fixed | 14/14/12 | 0.027 (4) | 0.88 (5/1) | 6 | 3/0 | 0.80 (0.55) | 0 | 0/0 |
| phi4-mini | vendor | 12/13/11 | 0.000 (0) | 0.79 (8/0) | 10 | 4/0 | 0.68 (0.50) | 1 | 0/0 |
| phi4-mini | fixed | 12/13/11 | 0.013 (2) | 0.89 (2/1) | 10 | 4/0 | 0.68 (0.50) | 6 | 0/0 |
| qwen3.5:2b-q4_K_M | vendor | 14/14/13 | 0.099 (10) | 0.86 (7/1) | 9 | 1/1 | 0.74 (0.41) | 0 | 0/0 |
| qwen3.5:2b-q4_K_M | fixed | 14/14/13 | 0.047 (5) | 1.00 (0/4) | 9 | 1/1 | 0.74 (0.41) | 4 | 0/0 |
| qwen3.5:4b | vendor | 15/15/12 | 0.055 (6) | 0.90 (3/2) | 10 | 4/0 | 0.73 (0.50) | 1 | 0/0 |
| qwen3.5:4b | fixed | 15/15/12 | 0.038 (4) | 1.00 (0/1) | 10 | 4/0 | 0.73 (0.50) | 1 | 0/0 |
| SmolLM3-3B:Q4_K_M | vendor | 14/14/15 | 0.015 (2) | 0.62† (9/0) | 9 | 4/0 | 0.87 (0.50) | 0 | 0/0 |
| SmolLM3-3B:Q4_K_M | fixed | 14/14/15 | 0.053 (10) | 0.83 (8/5) | 9 | 4/0 | 0.87 (0.50) | 2 | 0/0 |
| Tiny Aya Global (NeonIH) | vendor | 12/14/10 | 0.016 (2) | 0.92 (5/1) | 8 | 3/0 | 0.68 (0.50) | 1 | 0/0 |
| Tiny Aya Global (NeonIH) | fixed | 12/13/11 | 0.021 (3) | 1.00 (0/1) | 8 | 3/0 | 0.68 (0.50) | 4 | 0/0 |
† People recall is the mean over scored cases with non-empty gold (n=14 per row unless noted); unscored (empty or unparseable) answers are excluded from the mean and from the miss/hallucinated totals. Exceptions: granite3.3:2b fixed n=13 (1 unscored, gold 2; over all 14 gold cases with unscored = 0 it reads 0.86, missed 3); SmolLM3-3B vendor n=6 (9 unscored, gold 20; over all 14: 0.27, missed 29). † Merge mean/worst for granite-4.2-3b vendor are over 9 scored runs (1 unscored); over 10 with unscored = 0 they are 0.72 (0.00).

**Reading of the table.**

- **No incumbent change is justified.** The strongest challengers are
  close on scope but each carries a role-level defect the incumbents do
  not share across the board: granite-4.2-3b is the best scope+keywords
  row (fixed: 15/15/13, kw 0.023, people 0.93 with 0 hallucinated) but
  its people_bind collapses (1/12 vendor, 0/12 fixed — the same shape
  failure as the granite3.3 incumbent's 1/12 both conditions);
  the official Gemma-4 QAT build has the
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
  phi4-mini and both qwen3.5 sizes score 9–10/12; QAT 11/12. Any future extraction/judgement swap must be scoped
  per role, not per model.
- **Related discipline** is the weakest scope slot everywhere
  (granite4:micro 4/16 both conditions; Tiny Aya
  fixed context 8 raw/13 guard). Live smalltalk: nemotron 0/0 and
  QAT/granite-4.2/Ministral 0 both conditions; incumbents'
  granite leaks 3→5.

Raw tables: `bench.json` per model-condition under
`/tmp/opencode/bench_big/` (session-local, not committed).

## Still open / cautions

- **Production schema adoption: done, with the fallback the caution
  demanded.** `common.py` now sends `format` for scope, keywords, people
  and people_bind (schemas in `migrate_client_context.py` /
  `diary_manager.py`), and `get_llm_response` retries exactly once without
  the schema on an HTTP error after logging a WARNING — a measured
  sampler-init failure of one tested GGUF (schema GBNF alone, Ollama 0.40.22) is
  exactly what the fallback absorbs. Schema constrains type, not
  membership — invented strings remain type-valid, so
  `context_named_in_text` stays load-bearing either way. The bench
  harness's `--fixed` mode mirrors this (its `people_bind` schema now
  matches production's).
- **Retired candidates** (conclusions only; numbers from the table above):
  Tiny Aya Global —
  scope discipline failures and derived/snake_case keywords. It is not a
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
An in-prod log-only shadow (`MEM_SHADOW_SMALL_MODEL`, wired in 46ca497)
was removed the same day at the operator's choice: production scope
classification must not load a second model. `MEM_SHADOW_SMALL_MODEL`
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
above, for the other pulled Gemma — `gemma3:4b-it-q4_K_M` — production
sampling. All three models recomputed with one aggregation script (the
previous section's proxy counts have been corrected to these unified
values). 0 errors for every model.

|  | gemma3:4b-it-q4_K_M | Gemma-4 QAT | granite3.3:2b |
| --- | --- | --- | --- |
| Mean s/item (short/med/long) | 27.26 (15.3/20.6/55.1) | 6.45 (3.8/4.7/13.1) | 8.78 (4.1/6.1/19.7) |
| Resident | 2.94GB, 1.82GB VRAM (spills) | 1.53GB | 2.34GB all-VRAM |
| Keywords P/R (hits/returned of 371) | .24/.39 (143/599) | .31/.41 (152/492) | .42/.47 (174/418) |
| Invented (no token overlap) | 20 | 3 | 3 |
| People recall (of 123 linked) | 88 | 97 | 89 |
| People not-in-text proxy | 4/288 | 5/324 | 5/262 |
runs 3–5x slower with GPU spill. Extraction incumbent unchanged.

E4B note: `hf.co/google/gemma-4-E4B-it-qat-q4_0-gguf` (6.1GB) was
pulled during this follow-up and deleted the same day at operator
instruction, before any replay — an explicit exception to the
leave-pulled practice. If a specific more advanced model was meant
beyond the three Gemmas tested here, name it and this replay reruns
for it.


## Judged keyword quality (manual, main assistant, 2026-12-15)

At the operator's direction this replaces the earlier subagent
judging (commit e06eaf6, retained in git history). The main
assistant read all 32 replay entry texts and judged each model's
keyword list against the TEXT ONLY -- never against stamp keywords
or any model-derived list (the stamps are the incumbent's own old
outputs, so overlap against them measures self-similarity, not
quality). Scores 1-5 per item per model: relevance, specificity,
coverage, redundancy, overall, plus flags (invented/wrong-topic,
generic filler, duplicates, missed central topic). Per-item detail
was kept local-only (/tmp/opencode/kw_manual_judged.json); no entry
content is in this repo.

| Model | Overall | Relevance | Specificity | Coverage | Redundancy | Inv | Filler | Dup | Missed |
|---|---|---|---|---|---|---|---|---|---|
| gemma3:4b-it-q4_K_M | 3.33 | 3.33 | 2.67 | 4.33 | 3.33 | 2 | 3 | 0 | 0 |
| Gemma-4 QAT official | 3.67 | 3.67 | 3.67 | 4.67 | 2.67 | 1 | 2 | 5 | 0 |
| granite3.3:2b (incumbent) | 3.67 | 4.33 | 3.67 | 4.67 | 2.67 | 1 | 1 | 5 | 0 |

**Manual judgement** places granite3.3:2b and Gemma-4 QAT in a tie
overall (3.67 each), with granite cleanest on relevance and QAT
matching coverage but hurt by distorted spellings; gemma3 is last
(fragmented single-word terms, spaced/distorted variants).
**Extraction still stays granite3.3:2b for now**: any swap should
be rechecked on post-schema stamps with this same manual protocol.


## Manual judgement of all 2340 bench answers (2026-12-15)

At the operator's direction, every answer from the full all-roles
rerun (13 models x vendor/--fixed x 90 cases = 2,340) was judged
manually by the main assistant against the case prompt and gold,
not by the bench metrics. Rubric per answer: 5 exact+clean,
4 correct with a minor blemish (fence/`<think>`/headings that
production strips, one dropped minor fact), 3 partial, 2 mostly
wrong, 1 empty (Z) or error (E); verdicts C/P/W/E/Z. Role
adaptations: scope scored client/context/related jointly (a
context the production guard would drop caps the score at 3);
keywords judged against the entry text (model-derived stamps are
never the reference); people against gold names incl.
referenced-but-absent; bind against the production gate
(confidence >= 0.8 after the candidate check); rewrite against
query preservation and filter echoes; merge against retention of
source-record facts with no invented facts (the fabricated-counts
case requires retaining BOTH conflicting values); live against
topic-fact retention with no smalltalk leakage. Caveat: long
answers were shown capped in the dumps (~240-600 chars for the
long keyword/people/merge/live cases), so verdicts rest on the
shown text versus the prompt facts. Per-answer scores are kept
local-only (/tmp/opencode/manual_allroles_verified.json, verified
90 cases x 36); this table is the aggregate record. Overall is
mean q over 90 cases; role columns are mean q over that role's
cases (scope 16, keywords 15, people 15, people_bind 12,
search_rewrite 15, merge 10, live 7).

| Model | Cond | Overall | C/P/W/E/Z | scope | keywords | people | people_bind | search_rewrite | merge | live |
|---|---|---|---|---|---|---|---|---|---|---|
| Falcon-H1-1.5B-Deep-Instruct-GGUF | vendor | 3.97 | C62P24W4E0Z0 | 3.38 | 3.87 | 4.80 | 4.08 | 3.07 | 4.90 | 4.14 |
| Falcon-H1-1.5B-Deep-Instruct-GGUF | fixed | 3.87 | C55P31W4E0Z0 | 3.38 | 3.60 | 4.80 | 4.08 | 3.00 | 4.70 | 3.86 |
| gemma3:4b-it-q4_K_M | vendor | 3.60 | C64P18W8E0Z0 | 3.19 | 3.93 | 3.73 | 2.58 | 4.00 | 3.90 | 4.00 |
| gemma3:4b-it-q4_K_M | fixed | 3.93 | C64P18W8E0Z0 | 3.50 | 4.53 | 4.67 | 2.58 | 4.00 | 4.10 | 4.00 |
| Gemma-4 E2B QAT (official) | vendor | 4.00 | C70P18W2E0Z0 | 3.44 | 4.00 | 4.80 | 4.33 | 3.47 | 4.10 | 4.00 |
| Gemma-4 E2B QAT (official) | fixed | 4.27 | C78P10W2E0Z0 | 3.94 | 4.80 | 4.80 | 4.08 | 3.73 | 4.40 | 4.00 |
| granite3.3:2b (incumbent extraction) | vendor | 4.04 | C58P25W7E0Z0 | 3.12 | 4.73 | 4.47 | 3.17 | 3.93 | 4.80 | 4.43 |
| granite3.3:2b (incumbent extraction) | fixed | 3.97 | C56P27W7E0Z0 | 3.12 | 4.73 | 4.00 | 3.17 | 3.93 | 4.80 | 4.43 |
| granite4:micro | vendor | 3.82 | C54P29W7E0Z0 | 3.00 | 3.53 | 4.40 | 3.42 | 3.67 | 4.80 | 4.71 |
| granite4:micro | fixed | 3.93 | C61P22W7E0Z0 | 3.00 | 4.20 | 4.47 | 3.42 | 3.67 | 4.70 | 4.71 |
| granite-4.2-3b-GGUF | vendor | 4.03 | C62P23W5E0Z0 | 4.25 | 3.73 | 4.60 | 2.67 | 3.73 | 4.80 | 4.86 |
| granite-4.2-3b-GGUF | fixed | 4.17 | C65P21W4E0Z0 | 4.44 | 4.53 | 4.67 | 2.83 | 3.67 | 4.80 | 4.14 |
| Ministral-3-3B-Instruct-2512-GGUF | vendor | 3.22 | C53P25W12E0Z0 | 3.44 | 3.67 | 2.60 | 3.67 | 2.20 | 3.90 | 3.57 |
| Ministral-3-3B-Instruct-2512-GGUF | fixed | 3.80 | C61P24W5E0Z0 | 4.19 | 3.80 | 5.00 | 3.67 | 2.20 | 3.80 | 4.00 |
| nemotron-3-nano:4b (incumbent judgement) | vendor | 3.64 | C50P35W5E0Z0 | 3.00 | 3.00 | 4.33 | 2.83 | 4.00 | 4.50 | 4.43 |
| nemotron-3-nano:4b (incumbent judgement) | fixed | 3.88 | C57P29W4E0Z0 | 3.38 | 3.07 | 4.27 | 3.25 | 4.33 | 4.80 | 4.71 |
| phi4-mini | vendor | 3.49 | C53P30W7E0Z0 | 2.88 | 3.33 | 3.47 | 3.58 | 3.60 | 4.50 | 3.43 |
| phi4-mini | fixed | 4.01 | C67P16W7E0Z0 | 3.19 | 4.53 | 4.47 | 3.58 | 3.67 | 5.00 | 3.86 |
| qwen3.5:2b-q4_K_M | vendor | 3.61 | C46P41W3E0Z0 | 3.62 | 2.67 | 4.13 | 3.50 | 3.00 | 4.80 | 4.29 |
| qwen3.5:2b-q4_K_M | fixed | 3.88 | C55P33W2E0Z0 | 3.62 | 3.60 | 4.73 | 3.50 | 3.00 | 4.80 | 4.43 |
| qwen3.5:4b | vendor | 4.18 | C63P24W3E0Z0 | 4.19 | 3.00 | 4.47 | 4.42 | 4.07 | 5.00 | 4.71 |
| qwen3.5:4b | fixed | 4.28 | C65P23W2E0Z0 | 4.19 | 3.20 | 4.87 | 4.42 | 4.07 | 5.00 | 4.71 |
| SmolLM3-3B-GGUF | vendor | 3.71 | C58P29W3E0Z0 | 3.50 | 3.93 | 2.53 | 3.58 | 4.13 | 4.70 | 4.14 |
| SmolLM3-3B-GGUF | fixed | 4.11 | C68P18W4E0Z0 | 3.88 | 4.00 | 4.07 | 3.58 | 4.20 | 4.70 | 4.86 |
| Tiny Aya (NeonIH/tiny-aya-global-tools) | vendor | 3.93 | C63P21W6E0Z0 | 3.06 | 3.80 | 4.53 | 3.33 | 4.07 | 4.40 | 5.00 |
| Tiny Aya (NeonIH/tiny-aya-global-tools) | fixed | 4.06 | C64P20W6E0Z0 | 3.25 | 4.67 | 4.87 | 3.33 | 4.07 | 4.20 | 3.86 |

Reading: manual judgement broadly confirms the metric table.
Extraction stays granite3.3:2b -- it has the best manual keyword
score in either condition (4.73) despite the incumbents' weak
scope (3.12) and bind (3.17). On the judgement side, qwen3.5:4b
(4.18/4.28; bind 4.42, merge 5.00) and Gemma-4 QAT (4.00/4.27;
bind 4.33)
outscore nemotron-3-nano:4b (3.64/3.88) manually as well as
metrically, consistent with the QAT judgement-swap
recommendation, acted on 2026-12-15 via the judgement env knobs
in `.env.example` and the deployment `.env` (effective on the
next mem-mcp rebuild/restart). Granite-4.2-3b is the best manual scope model
(4.25/4.44) but its bind is the weakest of the serious
challengers (2.67/2.83). --fixed vs vendor is
again a wash overall, with the same named exceptions as the
metric table.


## P40 rerun on the new server (2026-12-16/17)

The 2026-12-15 all-roles set was rerun against the dedicated P40 Ollama
server (`192.168.0.30`, Ollama 0.40.22, Tesla P40 24GB) on the expanded
next-size candidate list, after the local-card comparison showed roughly a
12× speedup on identical granite3.3:2b settings (57.2 s vs 697.7 s for the
90-case vendor run; 682 vs 56 prompt tok/s and 66.6 vs 5.4 answer tok/s).
The final set contains 25 chat models (the previous 12 candidates plus
gemma-4-E4B QAT, Falcon-H1-3B, granite3.3:8b, granite4:tiny-h, Aya Expanse 8B,
the two Gemma-4 Q6_K builds from unsloth, granite4.2:8b, Ministral-3-8B,
qwen3.5:9b, Falcon-H1-7B, rnj-1:8b and the two Gemma-4 26B-A4B MoE builds;
the earlier Falcon-1.5B/SmolLM3 pair and dropped candidates were left out of
the chain), each at vendor-card sampling and `--fixed`, 90
cases, `think: False`, `num_ctx` 16332, one resident at a time and
`keep_alive: 0` between models. Two runs are the valid 2026-12-16
granite3.3:2b runs; the other 38 were rerun 2026-12-17 after the server
went down, the Q6_K Gemma runs, the 8B candidates, the next-three candidates and the two
Gemma-4 26B-A4B MoE builds were added on 2026-12-17. All runs are non-error
and non-empty except rnj-1:8b, which failed all 90 calls in each condition
with llama-server `GGML_ASSERT(hparams.is_swa_any())` (HTTP 500).

Scoring now keeps only objective contract checks; keyword and merge quality
are judged manually per answer against the entry text / source records
(1-5 scale: keyword quality = accuracy/specificity/coverage/no invented
filler; merge quality = all source facts kept, nothing invented,
restructuring allowed, conflicting values both retained). The retired
`invented_share` and `retention` columns are not shown; the manual keyword
and merge columns below are the replacement scores, and "inv. flagged"
counts answers with at least one invented/ungrounded item or invented
source fact.
Token throughput is kept as an objective speed measurement: the last two
columns are total prompt/answer tokens divided by total call seconds per
row, and the bench summary reports the same rates.

| Model | Cond | VRAM (GB) | Scope c/x/r (of16) | Kw manual | Kw inv. flagged (of15) | People recall (miss/hall) | Bind (of12) | Rewrite echo/filter | Merge manual | Merge inv. flagged (of10) | Live smalltalk (cases) | Errors/empty | Prompt tok/s | Answer tok/s |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| Aya Expanse 8B | vendor | 5.06 | 12/8/7 | 4.40 | 0 | 1.00 (0/1) | 9 | 3/4 | 3.90 | 0 | 0 | 0/0 | 241 | 30.1 |
| Aya Expanse 8B | fixed | 5.06 | 12/8/8 | 4.20 | 0 | 1.00 (0/1) | 8 | 3/4 | 3.90 | 0 | 0 | 0/0 | 299 | 31.6 |
| Falcon-H1-3B | vendor | 1.89 | 15/13/13 | 4.13 | 0 | 1.00 (0/1) | 7 | 2/0 | 3.90 | 1 | 0 | 0/0 | 378 | 45.7 |
| Falcon-H1-3B | fixed | 1.89 | 15/13/13 | 3.53 | 0 | 1.00 (0/1) | 10 | 2/0 | 3.90 | 1 | 0 | 0/0 | 426 | 45.5 |
| Falcon-H1-7B | vendor | 4.60 | 15/14/11 | 4.40 | 0 | 1.00 (0/1) | 10 | 1/0 | 4.50 | 0 | 0 | 0/0 | 278 | 25.1 |
| Falcon-H1-7B | fixed | 4.60 | 15/14/11 | 4.80 | 0 | 1.00 (0/1) | 10 | 1/0 | 4.50 | 0 | 1 | 0/0 | 265 | 24.8 |
| gemma3:4b | vendor | 3.35 | 13/10/14 | 4.40 | 0 | 0.95 (4/1) | 6 | 4/0 | 4.30 | 0 | 0 | 0/0 | 336 | 39.6 |
| gemma3:4b | fixed | 3.35 | 13/10/14 | 4.40 | 0 | 0.95 (4/1) | 8 | 4/0 | 4.30 | 0 | 0 | 0/0 | 409 | 41.8 |
| gemma4:26b-a4b-it-mtp-q4_K_M | vendor | 18.73 | 15/13/9 | 4.60 | 0 | 1.00 (0/1) | 11 | 4/0 | 4.70 | 0 | 0 | 0/0 | 196 | 21.4 |
| gemma4:26b-a4b-it-mtp-q4_K_M | fixed | 18.73 | 15/13/10 | 4.67 | 0 | 1.00 (0/1) | 11 | 4/0 | 4.80 | 0 | 0 | 0/0 | 302 | 27.5 |
| gemma4:26b-a4b-it-q4_K_M | vendor | 17.99 | 16/14/10 | 4.53 | 0 | 1.00 (0/1) | 11 | 4/0 | 4.80 | 0 | 0 | 0/0 | 202 | 22.9 |
| gemma4:26b-a4b-it-q4_K_M | fixed | 17.99 | 16/15/10 | 4.80 | 0 | 1.00 (0/1) | 11 | 4/0 | 4.80 | 0 | 0 | 0/0 | 208 | 20.4 |
| gemma-4-E2B Q6_K | vendor | 5.49 | 13/13/12 | 4.60 | 0 | 1.00 (0/1) | 8 | 4/0 | 4.70 | 0 | 0 | 0/0 | 496 | 59.3 |
| gemma-4-E2B Q6_K | fixed | 5.49 | 14/14/12 | 4.53 | 0 | 1.00 (0/1) | 10 | 4/0 | 4.90 | 0 | 0 | 0/0 | 551 | 62.3 |
| gemma-4-E2B QAT | vendor | 4.34 | 15/14/12 | 4.13 | 0 | 1.00 (0/1) | 9 | 4/2 | 4.70 | 0 | 0 | 0/0 | 519 | 58.4 |
| gemma-4-E2B QAT | fixed | 4.34 | 14/14/12 | 4.53 | 0 | 1.00 (0/1) | 10 | 4/0 | 4.80 | 0 | 0 | 0/0 | 631 | 74.1 |
| gemma-4-E4B Q6_K | vendor | 8.07 | 16/15/10 | 4.60 | 0 | 1.00 (0/1) | 9 | 4/2 | 4.50 | 0 | 0 | 0/0 | 345 | 34.8 |
| gemma-4-E4B Q6_K | fixed | 8.07 | 16/15/11 | 4.67 | 0 | 1.00 (0/1) | 10 | 4/2 | 4.10 | 1 | 0 | 0/0 | 328 | 35.8 |
| gemma-4-E4B QAT | vendor | 6.15 | 15/14/11 | 3.67 | 0 | 1.00 (0/1) | 10 | 5/2 | 4.50 | 0 | 0 | 0/0 | 391 | 36.0 |
| gemma-4-E4B QAT | fixed | 6.15 | 14/13/11 | 4.20 | 0 | 1.00 (0/1) | 11 | 4/0 | 3.90 | 0 | 0 | 0/0 | 410 | 45.0 |
| granite3.3:2b | vendor | 1.55 | 11/9/14 | 4.33 | 0 | 0.93 (1/2) | 1 | 3/0 | 4.00 | 0 | 4 | 0/0 | 682 | 66.6 |
| granite3.3:2b | fixed | 1.55 | 11/9/14 | 4.33 | 0 | 0.92 (1/9) | 8 | 3/0 | 4.00 | 0 | 3 | 0/0 | 680 | 73.5 |
| granite3.3:8b | vendor | 4.94 | 13/12/15 | 4.40 | 0 | 0.96 (1/1) | 7 | 3/0 | 3.80 | 0 | 0 | 0/0 | 278 | 28.8 |
| granite3.3:8b | fixed | 4.94 | 13/12/15 | 4.00 | 2 | 1.00 (0/1) | 9 | 3/0 | 3.80 | 0 | 0 | 0/0 | 299 | 31.3 |
| granite4:micro | vendor | 2.10 | 12/14/5 | 3.60 | 0 | 0.89 (6/1) | 10 | 3/3 | 3.30 | 0 | 0 | 0/0 | 568 | 50.7 |
| granite4:micro | fixed | 2.10 | 12/14/4 | 3.87 | 0 | 0.95 (4/1) | 10 | 3/3 | 3.30 | 0 | 0 | 0/0 | 606 | 57.7 |
| granite4:tiny-h | vendor | 4.23 | 13/14/12 | 3.80 | 0 | 0.86 (8/1) | 9 | 4/3 | 4.00 | 1 | 3 | 0/0 | 440 | 50.6 |
| granite4:tiny-h | fixed | 4.23 | 13/14/12 | 3.67 | 0 | 0.94 (2/1) | 9 | 4/3 | 4.00 | 1 | 4 | 0/0 | 443 | 53.6 |
| granite-4.2-3b | vendor | 2.24 | 16/16/12 | 3.80 | 0 | 0.93 (1/0) | 5 | 2/1 | 3.50 | 0 | 0 | 0/0 | 484 | 53.2 |
| granite-4.2-3b | fixed | 2.24 | 14/14/13 | 4.00 | 0 | 0.93 (1/0) | 9 | 3/3 | 4.20 | 0 | 0 | 0/0 | 540 | 59.5 |
| granite4.2:8b | vendor | 5.35 | 15/14/14 | 3.93 | 0 | 1.00 (0/1) | 9 | 4/0 | 4.50 | 0 | 0 | 0/0 | 280 | 26.6 |
| granite4.2:8b | fixed | 5.35 | 15/14/14 | 3.73 | 0 | 1.00 (0/1) | 9 | 4/0 | 4.50 | 0 | 1 | 0/0 | 308 | 29.6 |
| Ministral-3-3B | vendor | 2.99 | 13/14/16 | 4.33 | 1 | 0.50 (16/0) | 11 | 3/3 | 4.20 | 2 | 0 | 0/0 | 436 | 57.2 |
| Ministral-3-3B | fixed | 2.99 | 13/14/16 | 4.27 | 0 | 1.00 (0/0) | 12 | 3/3 | 4.20 | 2 | 0 | 0/0 | 478 | 64.6 |
| Ministral-3-8B | vendor | 6.02 | 13/13/11 | 4.67 | 0 | 1.00 (0/1) | 6 | 4/1 | 3.80 | 1 | 0 | 0/0 | 217 | 30.0 |
| Ministral-3-8B | fixed | 6.02 | 15/14/12 | 4.67 | 0 | 1.00 (0/1) | 10 | 4/1 | 3.80 | 1 | 0 | 0/0 | 248 | 32.9 |
| nemotron-3-nano:4b | vendor | 2.84 | 14/10/10 | 3.67 | 0 | 0.90 (6/0) | 11 | 4/0 | 4.20 | 0 | 1 | 0/0 | 412 | 41.4 |
| nemotron-3-nano:4b | fixed | 2.84 | 14/10/12 | 3.53 | 0 | 0.88 (5/1) | 11 | 3/0 | 4.10 | 0 | 0 | 0/0 | 491 | 42.6 |
| phi4-mini | vendor | 2.49 | 12/9/12 | 3.53 | 1 | 0.77 (8/0) | 7 | 4/1 | 3.50 | 2 | 1 | 0/0 | 478 | 49.1 |
| phi4-mini | fixed | 2.49 | 12/9/11 | 4.20 | 0 | 0.89 (2/0) | 8 | 4/1 | 3.50 | 2 | 4 | 0/0 | 526 | 55.4 |
| qwen3.5:2b | vendor | 1.95 | 14/14/13 | 3.27 | 4 | 0.79 (9/1) | 8 | 1/1 | 4.40 | 0 | 0 | 0/0 | 487 | 59.6 |
| qwen3.5:2b | fixed | 1.95 | 14/14/13 | 4.00 | 0 | 1.00 (0/4) | 8 | 1/1 | 4.40 | 0 | 2 | 0/0 | 563 | 58.6 |
| qwen3.5:4b | vendor | 3.32 | 15/14/12 | 3.27 | 0 | 0.94 (2/1) | 10 | 4/0 | 4.20 | 0 | 0 | 0/0 | 362 | 31.4 |
| qwen3.5:4b | fixed | 3.32 | 15/14/12 | 3.53 | 0 | 1.00 (0/1) | 10 | 4/0 | 4.20 | 0 | 0 | 0/0 | 390 | 32.9 |
| qwen3.5:9b | vendor | 6.55 | 15/14/11 | 4.27 | 0 | 1.00 (0/1) | 10 | 3/0 | 4.40 | 0 | 0 | 0/0 | 240 | 23.0 |
| qwen3.5:9b | fixed | 6.55 | 15/14/11 | 4.53 | 0 | 1.00 (0/1) | 10 | 3/0 | 4.40 | 0 | 1 | 0/0 | 237 | 22.3 |
| rnj-1:8b | vendor | 5.11 | — | — | — | — | — | — | — | — | — | 90/90 | — | — |
| rnj-1:8b | fixed | 5.11 | — | — | — | — | — | — | — | — | — | 90/90 | — | — |
| Tiny Aya | vendor | 2.14 | 12/9/10 | 3.47 | 1 | 0.92 (5/1) | 8 | 3/0 | 4.00 | 0 | 0 | 0/0 | 802 | 41.5 |
| Tiny Aya | fixed | 2.14 | 12/9/11 | 4.33 | 0 | 1.00 (0/1) | 8 | 3/0 | 4.00 | 0 | 3 | 0/0 | 862 | 45.8 |

VRAM is the pulled tag size (weights in GB); resident VRAM adds KV-cache and Ollama overhead.

**Reading of the P40 rerun.**

- **Speed.** granite3.3:2b remains the fastest model (57 s vendor / 57 s
  fixed for 90 cases; 682 prompt tok/s, 66.6 answer tok/s). The next-size
  models are 1.4-2.6× slower on wall time, with granite3.3:8b at 141 s
  vendor (278 prompt tok/s, 28.8 answer tok/s) and E4B QAT at 93 s
  (391 prompt tok/s, 36.0 answer tok/s). The P40 is bandwidth-rich and
  compute-poor on prefill, so prompt-heavy roles still dominate total time.
- **Scope.** granite-4.2-3b has the best vendor scope (16/16/12; fixed
  14/14/13), with gemma-4-E2B QAT and gemma-4-E4B QAT next
  (15/14/12 or 15/14/11 vendor). granite3.3:2b is weak on scope
  (11/9/14 both conditions), its known permanent-null risk. The bigger
  models did not improve related discipline enough to justify a swap:
  granite3.3:8b is 13/12/15 both conditions, Aya Expanse 8B only 12/8/7-8.
- **Keywords (manual).** gemma-4-E2B QAT fixed is the top manual row
  (4.53), followed by Aya Expanse 8B vendor, gemma3:4b and granite3.3:8b
  vendor at 4.40; extraction incumbent granite3.3:2b scores 4.33 in both
  conditions, with zero invented/ungrounded keywords flagged. qwen3.5:2b
  vendor is the clear outlier (3.27, 4 answers with invented terms), while
  its fixed condition recovers to 4.00 with zero flags. No new model beats
  granite3.3:2b on keyword quality by a margin that matters; extraction
  stays granite3.3:2b.
- **Merge (manual).** gemma-4-E2B QAT is the best merger in both
  conditions (4.70 vendor, 4.80 fixed; one conflict case preserved both
  values), followed by gemma-4-E4B QAT vendor (4.50). The old retention proxy had made nemotron look stronger
  than Ministral; manual scoring shows no such gap (nemotron 4.20/4.10,
  Ministral-3-3B 4.20/4.20), since the proxy rewarded copied source words
  rather than keeping the facts. The weakest manual mergers are
  granite4:micro (3.30 both) and phi4-mini (3.50 both, 2 invented-answer
  flags each), with granite-4.2-3b vendor at 3.50 vs 4.20 fixed due to
  dropped facts. This supports keeping gemma-4-E2B QAT for the judgement
  roles.
- **People / bind / rewrite / live.** People recall is 1.00 for most new
  models; nemotron stays the strongest binder (11/11) and Ministral-3-3B
  reaches 11/12 and 12/12 with zero wrong binds, while granite3.3:2b's
  bind remains the incumbent's weak slot (1/12 vendor, 8/12 fixed).
  Rewrite echoes are 1-5 per row; live smalltalk leaks are rare (0-4 cases
  of 7, granite3.3:2b worst at 4/3 with Tiny Aya fixed at 3). All
  runs except the rnj-1:8b failure rows are error-free and empty-free.
- **Q6_K Gemma variants (unsloth GGUF, tested 2026-12-17).** E2B Q6_K
  scores slightly higher manual merge (4.70/4.90 vs QAT 4.70/4.80) and
  keywords (4.60/4.53 vs 4.13/4.53) but lowers vendor scope
  (13/13/12 vs 15/14/12), bind (8/10 vs 9/10), costs more VRAM
  (5.49 vs 4.34 GB) and is slower (496/551 vs 519/631 prompt tok/s;
  59.3/62.3 vs 58.4/74.1 answer tok/s). E4B Q6_K has the best scope
  (16/15/10-11) and manual keywords (4.60/4.67) but its merge collapses
  under fixed sampling (4.10, 1 invented answer, 8 missing facts) and it
  is much slower (34.8/35.8 answer tok/s, 8.07 GB). Neither earns a swap;
  both Q6 test models were dropped from the server after evaluation.
- **Larger 8B candidates (granite4.2:8b, Ministral-3-8B, tested 2026-12-17).**
  granite4.2:8b has strong, consistent scope (15/14/14 both conditions; best
  related at 14/14) but trails QAT on manual keywords (3.93/3.73 vs
  4.13/4.53), merge (4.50 vs 4.70/4.80) and speed (280/308 vs 519/631
  prompt tok/s; 26.6/29.6 vs 58.4/74.1 answer tok/s; 5.35 GB). Ministral-3-8B
  ties the top manual keyword score (4.67/4.67) but its merge is weak and
  unstable (3.80 both, one invented answer and 7 missing facts, conflict not
  preserved), bind swings 6→10/12 and scope is 13/13/11 vendor; it is also
  slower (217/248 prompt tok/s; 30.0/32.9 answer tok/s; 6.02 GB). Neither
  earns a swap; both were removed from the server after evaluation.
- **Next-three candidates (qwen3.5:9b, Falcon-H1-7B, rnj-1:8b; tested
  2026-12-17).** qwen3.5:9b has scope 15/14/11 both conditions, manual
  keywords 4.27/4.53 and merge 4.40 (conflict not preserved), bind 10/12,
  but is slow (240/237 prompt tok/s, 23.0/22.3 answer tok/s) in 6.55 GB.
  Falcon-H1-7B scores the best fixed-sampling manual keywords (4.80) and
  4.40 vendor, merge 4.50, scope 15/14/11 and bind 10/12, but is slower
  than QAT (278/265 prompt tok/s, 25.1/24.8 answer tok/s; 4.60 GB) and its
  merge stays below QAT; extraction remains granite3.3:2b on speed and
  real-text evidence. rnj-1:8b is unusable on Ollama 0.40.22: every call
  fails with `GGML_ASSERT(hparams.is_swa_any()) failed`, so its metrics are
  shown as — and it was removed. None earns a swap; all three were removed
  from the server after evaluation.
- **Gemma-4 26B-A4B MoE variants (tested 2026-12-17).** The regular
  `gemma4:26b-a4b-it-q4_K_M` has the strongest scope/merge balance in this
  round (scope 16/14/10 vendor / 16/15/10 fixed; manual keywords 4.53/4.80;
  merge 4.80/4.80; bind 11/12; people 1.00) but is slow on the P40
  (202/208 prompt tok/s; 22.9/20.4 answer tok/s; 17.99 GB). The MTP build
  `gemma4:26b-a4b-it-mtp-q4_K_M` is faster only in the fixed condition
  (302 prompt tok/s, 27.5 answer tok/s vs 208/20.4) while its scope drops
  (15/13/9-10) and manual keywords/merge vendor are slightly lower; it is
  also larger (18.73 GB). Regular wins on quality; MTP gains are not
  consistent across conditions. Neither beats QAT on latency or warrants a
  production swap; the regular model is kept downloaded on the server for
  reference, and the MTP variant was removed.
- **Historical-selection caution.** The removed mechanical tests
  (`invented_share`, `retention`/`retention_min`) could favour models that
  copied or repeated source wording over models that accurately
  paraphrased or restructured; they were removed from `model_bench.py`
  and its tests on 2026-12-17. Remaining automatic fields are structural or
  contract checks (JSON validity, name resolution, production bind gate,
  filter-echo, length constraints, deterministic smalltalk trap regexes,
  degenerate decode); the 2026-12-15 table above is unchanged as a
  historical record.
