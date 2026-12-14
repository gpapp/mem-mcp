# Matching, Search Scoring & Scope-Priority Search

> Moved from AGENTS.md (lean pass): the full account lives here; AGENTS.md keeps only the hard rules and a pointer. When a rule here changes, update this file and check the AGENTS.md stub still states it correctly.

## Matching, Deduplication & Merge Safety

- `matching_utils.py` is the dependency-light home for shared matching, scope, merge-validation, candidate-resolution, and duplicate-scoring helpers.
- Duplicate candidates are filtered by compatible client/context scope. Exact identity evidence can be decisive; fuzzy evidence is blended with vector similarity and cannot override a weak vector by itself.
- Clusters must contain a threshold-qualified core member, which prevents weak bridge-shaped transitive clusters from being presented as duplicates.
- LLMs adjudicate bounded candidate sets and return validated IDs. They do not directly select arbitrary graph nodes or mutate storage.
- `merge_facts` resolves every target for the current user before calling update or delete operations. The merge master records `pendingQdrantDeletes` after Neo4j deletion; `sync_orphans()` retries those deletions and clears the marker only after Qdrant accepts the cleanup.
- Merge work remains cross-store rather than globally transactional. Keep the recovery marker and startup reconciliation path intact when changing merge behavior.


## Search Scoring & Confidence

`db_search_memories` returns three independent numbers per result. Do not confuse them:

- `score` — legacy blended value (vector similarity + additive name heuristics, range ~0.3–3.2). Used for **ranking only**. It is not a similarity and must never be thresholded.
- `confidence` — normalized 0–1 from `identity_confidence()` in `matching_utils.py`. `top_p` filters on **this**.
- `evidence` — the identity label behind the confidence: `exact` / `alias` / `first+last` / `first_name` (same record) vs `surname_strong` / `fuzzy_name` / `partial_token` / `name_conflict` / `none` (near miss).
- `scopeStrength` — the **third** number, and it is not about the query at all: how well the record matches the client/project the caller *asked for*. Sort key is `(scopeStrength, score, confidence)`. See "Scope-Priority Search" below; the one thing to carry from here is that `scopeStrength` must never be folded into `confidence`.

Rules that matter when changing this code:

- `top_p` is a real confidence gate. Results at or above it are returned first; results below are appended after, flagged `weak: True` and capped at `WEAK_RESULT_LIMIT`. The escape hatch preserves recall, so a tighter floor alone does not cause silent "no results".
- A name-shaped query with weak identity evidence has its **vector** component damped (`VECTOR_DAMP_MISS` / `VECTOR_DAMP_CONFLICT`). Without this, a misspelling of someone absent returns a confident stranger: `'Radoslav'` scored a success against `'Oleg Tolstashov'`.
- A clearly conflicting first name is a veto (`EVIDENCE_CONFLICT`), not a deduction. A shared surname cannot rescue it — `'Ben Deutsche'` vs `'Lukas Deutsch'` is two different people.
- `people_match_allowed` is the trust boundary for auto-created MENTIONS links (`diary_manager.py`, `migrate_client_context.py`). It gates on confidence and rejects anything `weak`. It previously gated on the blended `score` with 1.2/1.6 thresholds, which passed a wrong person at 1.627.
- `db_search_diary` applies `top_p` to its own blended `score`. This is inconsistent with fact search by design of that older path — do not assume the two are interchangeable.
- Per-query ranking data is written to `logs/search_stats.log` via `log_search_stats()` in `common.py`. That logger is pinned to INFO and independent of `LOG_LEVEL` (production runs WARNING), so search data is never silenced by the app log level.

**When a query scores wrong and the log does not explain it, trace the query instead of guessing.** `search_diagnostics.py` runs one query through every stage — raw characteristics, the Neo4j substring pass, Qdrant vector scores before boosting, the boosted scores, the merged result — and writes each stage to `search_log.jsonl`, so the question "did this record miss on retrieval or only on ranking?" has an answer rather than an inference. Two companions sit on top of it: `search_batch_test.py` runs a fixed suite of queries covering the common failure modes and prints a pass/fail table, which is how a scoring change is checked against more than the one query that prompted it; `search_report.py` renders the accumulated log as a markdown report. All three are `python -m` entry points and are **dev tools run by hand** — nothing imports them, no test covers them, and they are not part of the request path. That is also why they are absent from the suites: a diagnostic that breaks is noticed when it is run, unlike a scorer.


## Scope-Priority Search

`search_facts` and `diary_search_entries` take `client` / `context`, and both **prioritise and never exclude**. The motivating case is two people called John, both at Deutsche Bank: asked for DB/AI Adoption, `John Lochas` must beat `John Benjamin Porter`; asked for SAP, the SAP people must come first. A record filed under another client, or under none, still comes back — it ranks lower. That is a design rule, not a tuning knob, and it is the reason the feature works at all.

- **The search rewriter echoes the filter line back as a keyword, and the guard is a stem match on
  the filter *keys*.** Measured: **69 of 469 rewrites** returned it, `"People category"` for 102
  distinct queries, all on one day, because the prompt puts `SEARCH FILTERS: category=People` in
  front of the query and a small model reads that as content to preserve. Each leak became an extra
  vector query at weight 0.85 next to the real name, and it was **cached for the TTL** so it was
  served repeatedly. `_is_filter_echo` matches `categor|client|context|scope` as *substrings*
  (`"categories"` must be caught) on whole keyword phrases, **not** as a token-subset test — a
  subset test would also drop `"bank"` under `client=Deutsche Bank`, and a recall loss is worse than
  the dilution this fixes. This is the same rule the scope classifier already applies to its own
  placeholder echo. Re-measure after deploy with
  `grep -c '"People category"' memory-vault.log`, which should hold at 102 until it ships, then go
  to 0.

- **The old implementation filtered, and that was wrong three times over.** It was a Qdrant `FieldCondition` on the payload key `clientName` *and* a Cypher `EXISTS((f)-[:FOR_CLIENT]->(:Client {name: $clientName}))`; both compared a **raw user string against the stored node name**, so `"DB"` against `Deutsche Bank (DB)` matched nothing and the search returned an empty list with no error anywhere. The `+0.3` scope boosts that were supposed to reorder the survivors ran *after* the filter, so they could never fire on a record the filter had kept. `ScopeIsRankedNotFilteredTests` in `test_cypher_safety.py` pins the absence of both shapes, and re-injecting either one fails it.
- **Resolution is a pure function, and the abbreviation path is the load-bearing half.** `plan_search_scope(client, context, clients)` in `matching_utils.py` returns `(client, context, client_evidence, context_evidence)`, always in the **stored** spelling. It tries a name's self-declared parenthetical first — `Deutsche Bank (DB)` declares `(DB)`, so `DB` is an *exact* hit — and only then falls back to `resolve_scope_name`. Without it, `resolve_scope_name('DB')` returns nothing: `SCOPE_NAME_MIN_CHARS = 4` drops every short name, which is right for fuzzy matching and fatal for an abbreviation. A context is resolved **only against the resolved client's own `contexts`**, because the failure this replaces was SAP SE being handed Deutsche Bank's `DB AI Adoption`; an unresolvable or ambiguous answer is `(None, …, SCOPE_EVIDENCE_NONE)`, which means "no scope signal" and never "no results". `db_plan_search_scope` in `client_manager.py` is the thin `db_list_clients` wrapper.
- **Tiers are `assigned > relevant > inferred`, and `context` is worth double.** `scope_strength()` scores the client axis and the context axis separately and sums them (`SCOPE_CONTEXT_WEIGHT = 2.0`) — the project is the finer discriminator, so it decides between two records of the same client. Per axis: an `IN_CONTEXT`/`FOR_CLIENT` edge is `assigned` (1.0), a `RELEVANT_TO` edge is `relevant` (0.45), and the name appearing in the record's own text is `inferred` (0.30). Anything else is the floor, `SCOPE_UNSCOPED = 0.10`, which is deliberately not zero: a misclassified record must still be findable, and at 0.0 "assigned to somebody else" and "not classified at all" would tie.
- **The context signal comes from the record text, not the `IN_CONTEXT` edge.** Both Johns have *no* `IN_CONTEXT` edge, and Lohcas has none precisely because the classifier's own `context_named_in_text` guard dropped it from a terse People fact — while that same text is what separates them (`DB AI Adoption` is in his, not in Porter's). So `scope_context_tier` infers from text. `ScopeSeparatesTheJohnsTests` pins the exact pair of real texts.
- **`RELEVANT_TO` has to be read explicitly.** `_backfill_qdrant` never writes it into a Qdrant payload, so `_db_relevant_scope()` in `fact_manager.py` reads it per search. A null-primary record's *only* scope evidence is a `RELEVANT_TO` link — the classifier writes those before it gives up on a primary — so a partition that reads only `clientName` demotes exactly the records the feature exists to rescue. That query's two halves are pinned because neither is guessable: `(n:Fact OR n:DiaryEntry)`, and `CASE WHEN rc:Context THEN 'context' END` (the manual UI path can point `RELEVANT_TO` at a project).
- **An explicitly requested client is never demoted for being inactive.** `INACTIVE_PENALTY` still applies to a pinned-inactive client found by an unscoped search, but it is skipped when the caller's own `client` is that client: `SAP SE` is `statusPinned=True` and holds 414 edges including Joao Bonin, and a caller who named it has said what they want. `ScopePrioritySearchTests` pins both halves.
- **`confidence` must never carry scope.** `identity_confidence()` returns `max(identity_strength, vector_confidence)` and `IDENTITY_STRENGTH["none"]` is `0.0`, so a scope term in that `max` would *outrank identity evidence* — a record assigned to the requested client whose name does not match at all would clear `top_p` and be rendered `confidence: 1.00 (name_conflict)`, on a docstring that tells the model ✅ records are safe to merge. `ScopeStaysOutOfConfidenceTests` asserts `identity_confidence` has no scope parameter at all. Note `raw_vector=0.9` saturates `vector_confidence` to 1.0, so those assertions use a mid vector.
- **`db_search_diary` keeps its own inconsistency** — `top_p` on the blended `score`, not on `confidence`. Scope ranking is applied to it identically; do not "fix" the threshold while you are in there.

### Narrowing filters: dates and people are not scope

`search_facts` and `diary_search_entries` take `after` / `before` / `person`, and
they are the **opposite** of `client` / `context` in exactly one way that
matters: scope ranks, these **remove**. A caller who names a date window or a
person has said which records are in question, not which should merely be
preferred, so a record outside the window is a wrong answer rather than a
lower-ranked one. Keep the two vocabularies distinct in every docstring — an
agent that reads "filter" for both will conclude the vault is empty about a
client it has plenty on.

Three rules came out of the ways this goes silently wrong, and each is a
different mechanism:

- **A window has to widen the fetch, not post-filter one page.**
  `DATE_WINDOW_FETCH_MULTIPLIER` (8, fact_manager.py) multiplies `fetch_limit`
  before the narrowing runs, for the same reason `CHUNK_FETCH_MULTIPLIER` does:
  a page sized for an unfiltered query answers a filtered one with nothing, and
  "no such meeting" is indistinguishable from "the window was too narrow to
  reach it". `SearchWindowCallSiteTests` pins the multiplication, because a
  helper that filters correctly is not a test of the fetch that feeds it.
- **A fact's date lives on the Neo4j node, not in its Qdrant payload.** Fact
  payloads carry `text`/`name`/`category`/`userId`/`metadata` and the scope keys,
  and no timestamp — so the window is a second batched read
  (`MATCH (f:Fact) WHERE f.id IN $ids RETURN … toString(f.timestamp)`) over the
  surviving ids, plus a Cypher clause in the exact-match pass where the date is
  free. Diary payloads *do* carry `timestamp`, so the diary path is a payload
  read with no second query. Do not "unify" the two by dropping a timestamp into
  the fact payload: existing points have none, and a filter that silently
  excludes every record written before the change is worse than the query it
  replaces.
- **`timestamp_in_window` compares on the prefix the bound specifies.** A plain
  `<=` against `before="2026-05-31"` excludes `2026-05-31T14:20:00Z`, i.e. the
  whole day — the user asks for "before June" and loses the 31st of May. A
  record with **no** timestamp is outside every window rather than inside it: a
  window is a claim about when something happened, and a record that cannot
  answer that question does not satisfy it.

`person` resolves through `resolve_person_name`, which is `people_match_allowed`
— the same gate that decides whether an extracted name may become a `MENTIONS`
edge — rather than a fresh comparison. The defect it exists to prevent is
exactly the defect a person filter would reintroduce: a misspelling of somebody
absent coming back as a confident stranger. Nothing above the threshold resolves,
and the caller then filters on the **literal** string, which is honest about
having found no record to compare against. `mention_in_text` is a whole-phrase
match with lookarounds, not a substring test: a substring keeps every record
mentioning "timeout" when the caller asked about "Tim", which reads as a filter
working while it does nothing.

**An explicit range beats date phrasing in the query.** `rewrite_search_query`
grew a `no_dates` flag, which goes into the cache key (the same query under a
window is a different question), adds a "do not add or infer any date
expression" rule to the system prompt, and then runs `strip_date_variants` over
whatever comes back — because a prompt is not a guard. `is_date_expression`
matches only **whole** phrases, so `SAP 2026 roadmap` survives; dropping it would
delete the topic as well as the range. `strip_date_variants` never returns an
empty list for the same reason the window widens the fetch: a filter that returns
nothing is worse than one that returns something to filter.
