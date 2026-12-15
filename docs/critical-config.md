# Critical Config

> Moved from AGENTS.md (lean pass): the full account lives here; AGENTS.md keeps only the hard rules and a pointer. When a rule here changes, update this file and check the AGENTS.md stub still states it correctly.

## Critical Config

- `MEM_NEO4J_PASSWORD` (also mapped to `NEO_PASS` in docker-compose)
- Embedder: pull the configured `MEM_EMBEDDER_MODEL` into Ollama (defaults to `nomic-embed-text`)
- Query LLM: `LLM_QUERY_MODEL` (used for search rewriting, scope classification and both diary extractors). **Set `MEM_SCOPE_MODEL` as well** — the scope classifier is the slow path, and because `MEM_SCOPE_MODEL` defaults to the query model, setting only one of them leaves the expensive half of the work on a different quant than the one you measured.
- **The GPU reservation is in `docker-compose.yml`, and a CPU-only host is the one that carries an overlay.** It used to be a separate `docker-compose.gpu.yml` merged with `-f`, and the reason that was wrong is the failure it caused **twice**: a bare `docker compose up -d` recreated ollama with no reservation, so it started healthy, answered every request, and produced entirely plausible latencies — it was just CPU inference. 2026-09-29 (while reducing `OLLAMA_CONTEXT_LENGTH`, which looked like a clean change) and the 2026-10-27 note rewrite (`_ollama_timing`) were both this, and neither had anything in the log to say so. The default now *is* the GPU request, so that mistake cannot be made on a GPU host. On a host with no NVIDIA driver compose fails at create time instead — `could not select device driver "" with capabilities: [[gpu]]`, or `error gathering device information ... /dev/nvidia0: no such file or directory` — which is the safe direction for the mistake to happen in.
  - **That refusal is not a bug, and it is not Ollama's CPU fallback.** Ollama picks the CPU only once its container exists, and compose cannot omit a field conditionally, so the reservation is what has to go: `docker compose -f docker-compose.yml -f docker-compose.cpu.yml up -d`, where the overlay `!reset`s `deploy` and `devices` (Compose ≥ 2.24) and the operator also sets `MEM_GPU_EXPECTED=0` so the status strip stops reporting a fallback that is the intended state. Leave `OLLAMA_VULKAN` / `OLLAMA_IGPU_ENABLE` alone there — with no device nodes they are inert, and a second copy of them is a second thing to keep in step.
  - **The old rule — "adding a `deploy:` block to the base file is *not* the fix" — was about duplication, and merging is not duplication.** It was written when the alternative was a `deploy:` block in the base file *and* the overlay left in place, which drifts. There is one GPU statement now and no GPU overlay to drift from, so do not restore the split by quoting that sentence.
  - The only reliable check is still `docker exec ollama ollama ps`, and `100% CPU` means the model has no GPU layers. Read the bullet below before blaming the deploy for it.
- **A `100% CPU` label is not always the dropped overlay, and on 2026-10-28 it was not.** The ollama log showed `updated VRAM based on existing loaded models gpu=0 library=CUDA total="3.6 GiB" available="3.6 GiB"` — the reservation *was* applied and the scheduler saw the card through NVML — while the llama-server subprocess failed `cuInit` with `ggml_cuda_init: failed to initialize CUDA: unknown error`, listed no `CUDA0` device at all (`device_info` carried only the `CPU : Intel(R) Core(TM) i5-7600` row, and the memory breakdown only `Host`/`CPU_REPACK`), loaded zero GPU layers, and so reported `size_vram = 0`. The reservation was present — it is in `docker-compose.yml` and was never dropped — so nothing about the deploy was wrong. Read the two lines together before acting: `gpu=0 … library=CUDA total=3.6 GiB` means the card is *visible*, and a failed `cuInit` is the driver talking to the device, not memory pressure — it happens before any allocation, so over-commit is not the cause and `nvidia-smi` still answers. `OLLAMA_IGPU_ENABLE=0` drops Vulkan0 as well, so with neither CUDA nor Vulkan there is no GPU backend left and CPU inference is the only outcome. The cheap discriminator is to turn Vulkan on: a Vulkan model that runs means the card is alive and this is a CUDA/driver-layer fault; a Vulkan model that also dies means the device is wedged (Xid in `dmesg`, and a reboot or `nvidia-smi --gpu-reset`). Remedy order is `ollama stop` → `docker restart ollama` (which re-execs the runner) → host reboot; nothing inside the container fixes a `cuInit` failure. Detection is automated on both sides and the two halves are deliberately separate: the status strip warns (see "Server Status Widget"), and **`ops/gpu-watchdog.sh` with `ops/gpu-watchdog.{service,timer}` is host-side for the ops team** — no Docker socket and no `nvidia-smi` inside the app container, and the fault is driver/card state, so a container-side reset is not merely unsupported but aimed at the wrong layer. Its probe is behavioural (`size_vram` of a forced load, re-classified after `RECHECK_SECONDS` so a cold load does not fire it), it defaults to `ACTION=alert`, and `restart`/`reboot` are opt-in behind strike counting and a minimum interval.
- **The card can also be over-committed *with* the GPU, and that crashes the runner.** On 2026-10-27 a note rewrite (2422-token prompt) died with `ggml_vulkan: device lost on Vulkan0`; Ollama fell back to its CPU runner, that runner hit `GGML_ASSERT(batch.slot_batched || batch.size() == 0)` and dumped core, and every later call failed too — including plain searches, with nothing in the app to explain it. The defaults are what over-commit a 4 GB card shared with ASR (1.25 GB): `OLLAMA_MAX_LOADED_MODELS` defaults to 3×GPU count (granite 2.34 + nemotron 2.63 + embedder ≈ 5.2 GB) and `OLLAMA_NUM_PARALLEL` defaults to auto, multiplying the KV cache of a context already sized for the merge path. Compose now pins **`OLLAMA_MAX_LOADED_MODELS=2`** (embedder + one chat model — the most this card holds) and **`OLLAMA_NUM_PARALLEL=1`**; drop to 1 model if the device is lost again. `common._ollama_failure_hint()` turns that body into "restart ollama, then check `ollama ps`" instead of leaving a bare HTTP 500, and `OllamaFailureHintTests` pins it in both directions (`_ollama_timing`'s precedent: a hint that fires on every error sends the reader past the real one).
- **`OLLAMA_CONTEXT_LENGTH` must be sized against the merge path, not the extractors.** Everything else is windowed — `MEM_PEOPLE_WINDOW`/`MEM_KEYWORD_WINDOW` are *chars*, ~3.6 per token, and a call only ever sees one window, so a 30k-char diary entry costs ~2000 tokens regardless of its length. The merge draft is the one call that is not windowed: it `json.dumps` the full text of every selected record with no cap. Measured against real facts (longest 3055 chars), `max_cluster` 4/8/12/20 → 3783/6393/8801/**13103** prompt tokens. So 16332 covers the full allowed range — barely, 2.3k spare at 20 — and 8192 would have broken at `max_cluster=12`. Cutting it bought 3 points of GPU residency (80%→83%) and cost over half the merge headroom. The merge is the one path where a dropped tail is silent data loss, so it sets the ceiling, not the largest window.
- **A cold model load is 9-20s and is paid on the first call after any idle gap.** `OLLAMA_KEEP_ALIVE=30m` now pins it. Deliberately not `-1`: the card is 4 GB shared with ASR (1.25 GB), and holding a 3.3 GB chat model resident indefinitely starves the transcriber.
- **Verify the model is actually on the GPU before sizing anything against VRAM.** This was measured wrong for days: the Ollama service had no `deploy.resources.reservations.devices` and no `/dev/nvidia*` inside the container, so `ollama ps` reported `100% CPU` and every latency figure was CPU inference on 15 GiB of RAM with 7.1 GiB of swap already used. `docker exec ollama ls /dev/nvidia*` and `docker exec ollama ollama ps` are the two checks; `ollama ps` must say `100% GPU` for a model to be resident. Once the GPU was actually enabled, `qwen3.5:2b-q4_K_M` reported `100% GPU` and `gemma3:4b-it-q4_K_M` reported `49%/51% CPU/GPU` at 3.8 GB — i.e. the 4 GB card cannot hold it, so it pays a load per call. Registry sizes on a 4 GB card shared with ASR (1.25 GB): `qwen3.5:2b` 2.74 GB (Q8_0), `qwen3.5:2b-q4_K_M` 1.95 GB, `gemma3:4b-it-q4_K_M` 3.34 GB, `gemma4:e2b` 7.16 GB.
- **Correctness beats residency, and the deployment disagrees with the default.** `qwen3.5:2b` is the documented default but a 2b model completes fields rather than reasoning about them: on the same scope item, `qwen3.5:2b-q4_K_M` answered `{"client": "EPAM", "context": "PPC"}` in 32.4 s while `gemma3:4b-it-q4_K_M` answered the correct verdict in 5 consistent runs. The current `.env` sets **both** `MEM_SCOPE_MODEL` and `LLM_QUERY_MODEL` to `gemma3:4b-it-q4_K_M`. It also fixed a search-rewrite hallucination (`Thomas Kraikauer` → `["Thomas Kraikauer", "German actor", "film director"]` became `["Thomas Kraikauer", "Deutsche Bank"]`). That gemma3 run is now history — `.env` moved on to `phi4-mini` and then to `nemotron-3-nano:4b`, see above — but the reasoning stands: the model that answers correctly is the one to keep, and the gemma3 measurements are the evidence for why the 2b default was abandoned. Budget for the load cost: gemma3 stays warm, but a cold first call in each window is much slower, and a full reclassify is a multi-minute job under `MEM_LLM_TIMEOUT=300`.
- **The four chat roles are split across two models, and one knob cannot be right for all of them.** `MEM_EXTRACT_MODEL` (`granite3.3:2b`) covers extraction — diary keywords, people names, search rewriting — while `LLM_QUERY_MODEL`, `MEM_SCOPE_MODEL` and `MEM_MERGE_MODEL` stay on `nemotron-3-nano:4b` for judgement. `MEM_EXTRACT_MODEL` defaults to `LLM_QUERY_MODEL`, so an operator who sets nothing changes nothing.

  The split is not a preference; it is the asymmetry between an error you can repeat and one you cannot. Extraction failures are recoverable — re-running the extractor is cheap and overwrites the bad result. **A scope null is not**: it is stamped with `scopeCheckedSig` and never revisited, so it is permanent scope loss, and that is why the null count was the deciding measurement rather than speed or latency. Measured on this host, same prompts, against the real vault:

  | role | granite3.3:2b | nemotron-3-nano:4b |
  |---|---|---|
  | diary keywords | 99.0% precision, **0 invented** | 79.7%, 5 invented, 10 corrupted |
  | people names | F1 **0.938** | F1 0.920 |
  | speed on those two | **2.3-4.2x faster** | baseline |
  | scope nulls (permanent) | 2 | **0** |
  | merge adjudication | `review` on a true duplicate | **`merge`** (correct) |
  | merge draft retention | 90.7/5.1/9.3/14.6 — drops 3 of 4 records | 100/99.1/100/98.8 |

  **Do not collapse the split back to one model.** `ModelRoleRoutingTests` in `test_env_wiring.py` pins the call sites, and two of those tests are behavioural rather than source-shaped: they read the `model=` the lifted function was actually handed. That matters because the rewrite function swallows its own exceptions, so a missing `EXTRACT_MODEL` in the test's namespace degrades it to the heuristic fallback and the cache tests still pass while testing nothing.

  **Two models on one 4 GB card cannot both stay resident** (2.34 + 2.63 GB, plus ASR's 1.25 GB), so a role change evicts the other. That is the intended trade — the cheap high-volume role reloads fast and the expensive one stays warm across a reclassify — but it means a search immediately after a reclassify pays a load. `OLLAMA_KEEP_ALIVE=30m` covers the common case where one role dominates a session.

  **Search rewrite breaches `MEM_SEARCH_LLM_TIMEOUT=45` on a cold load on both models** (granite 65.5 s, nemotron 58.7 s; warm 2.6 s and 6.1 s). This is pre-existing and unchanged by the split, but it is now granite's load rather than nemotron's, and it is the one remaining measurement that argues for a higher `MEM_SEARCH_LLM_TIMEOUT`.

- **The live `.env` set all three chat models to `nemotron-3-nano:4b`** (now four roles across two models, above), and that replaced the `gemma3:4b-it-q4_K_M` recommendation below. It was changed because of a measured defect, not a preference. `phi4-mini` (the interim value, never documented) returned `[]` from the people extractor for *every* window of a 6.3k-char entry that opens with a `## Participants` heading naming six people — the answer was in the first 100 characters. Short inputs worked, so the failure was length-dependent, not a parsing bug and not truncation (`prompt_eval_count=1571` proves the prompt was fully evaluated). On the same entry, same prompt, same request shape, `nemotron-3-nano:4b` returned 20 names including all six participants. Search rewrite (12.5 s warm, inside `MEM_SEARCH_LLM_TIMEOUT=45`) and scope classification (16.2 s, valid `{"client", "context", "related"}`) were both re-verified on nemotron. **The people-extraction prompt needed no change** — the model was the defect. Do not "fix" that prompt.
- **A model swap is not free of re-verification.** The three chat roles have different contracts, and the one that was broken is not the one you would guess. Measure each role against the real input before declaring the swap good.
- **Two chat-model candidates were measured live (2026-12) and rejected** (Nanbeige4.2-3B,
  Tiny Aya Q4_K_M), each re-checked at vendor-recommended parameters, plus a full
  vendor-parameter rerun of every previously tested model and a fictional-sample rerun.
  The full measured record — parameters and their sources, residency/speed, probe
  outputs, verdicts, and the simplified-probe caveat — is in
  [`docs/tiny-model-tests.md`](docs/tiny-model-tests.md). Neither candidate is a swap
  for any role; the arbiter for future candidates remains `model_bench.py` per role.
- **Nemotron echoes the `(none)` context placeholder back as a context value.** This is the third string it (or its predecessor) has lifted out of the client list — see the list at `migrate_client_context.py:689-694`. The guard at `_classify_scope` drops an answered context when the client has no projects, so today this is harmless, but *only because all seven clients currently have zero contexts*. Give one client a project and that branch stops being a no-op.
- **What is not a chat model: `MEM_EMBEDDER_MODEL`.** It must stay an embedding model (`nomic-embed-text`). "Use the new model for everything" is not a safe reading of the chat knobs — pointing the embedder at a chat model silently invalidates every vector already in Qdrant, and nothing errors. Verified in the running container's env, not just in `.env`.
- Merge LLM: `MEM_MERGE_MODEL` defaults to `gemma4:e2b` and is used only for dashboard merge-draft generation; override it if the host GPU cannot run that model

- Scope backfill LLM: `MEM_SCOPE_MODEL` (defaults to the query LLM) classifies unlinked facts/diary entries against existing clients on startup; `MEM_SCOPE_BACKFILL=0` disables it, `MEM_SCOPE_CONCURRENCY` (default 3) caps parallel classifications
- Backups: `MEM_BACKUP_ENABLED` (default 1), `MEM_BACKUP_HOUR` / `MEM_BACKUP_MINUTES` (local server time, default 03:00), `MEM_BACKUP_KEEP` (default 14), `MEM_BACKUP_DIR` (default `<dirname LOG_DIR>/backup`)
- Graph: `MEM_GRAPH_MAX_NODES` (600) caps the records in one graph response, keeping the most connected — see "Build Graph Mode"
- Chunking: `MEM_CHUNK_CHARS` (3000), `MEM_CHUNK_MAX` (16), `MEM_CHUNK_OVERLAP` (200), `MEM_CHUNK_FETCH_MULTIPLIER` (3), and startup re-chunking `MEM_RECHUNK_ENABLED` / `MEM_RECHUNK_LIMIT` (200) / `MEM_RECHUNK_CONCURRENCY` (2) — see "Long Records & Chunking"
- Chat timeouts: `MEM_LLM_TIMEOUT` (default 300, background passes), `MEM_SEARCH_LLM_TIMEOUT` (default 45, search rewrite), `MEM_LLM_CONNECT_TIMEOUT` (default 10) — see "LLM Chat Reliability"
- Chat logging: `MEM_LLM_LOG_CHARS` (default 1000, `0` = sizes only) — how much of each prompt and answer reaches `memory-vault.log`
- Query rewrite cache: `MEM_QUERY_CACHE_TTL` (default 900s) and `MEM_QUERY_CACHE_MAX` (default 256 entries); either `0` disables the cache — see "Query Rewrite Cache"
- Embedding retries: `MEM_EMBED_RETRIES` (default 2) and `MEM_EMBED_RETRY_BACKOFF` (default 1.5, in seconds), `MEM_EMBED_MAX_CHARS` (default 8000) — see "Embedding Reliability"
- Server status widget: `MEM_STATUS_POLL_SECONDS` (default 10), `MEM_STATUS_HTTP_TIMEOUT` (default 8) and `MEM_GPU_EXPECTED` (default 1 — 0 silences the CPU-fallback warning on a host with no GPU) — see "Server Status Widget"
- Live notes: `MEM_ASR_WS_URL`, `MEM_LIVE_MODEL` (defaults to `MEM_EXTRACT_MODEL`), `MEM_LIVE_FACT_LIMIT` (100), `MEM_LIVE_REFERENCE_LIMIT` (12, the backstop on a note's links — see "The note is about the topic"), `MEM_LIVE_CONTEXT_TOKENS` (must track `OLLAMA_CONTEXT_LENGTH`), `MEM_LIVE_MIN_NUM_PREDICT` (1500, a refusal floor), `MEM_LIVE_NOTE_MAX_CHARS` (12000), `MEM_LIVE_WINDOW` (6000), `MEM_LIVE_TOOL_ROUNDS` (3, the tool-round ceiling — see "A pause is a thought"), `MEM_LIVE_TAIL_SILENCE_MS` (480, the pause tail — see "A pause ends the stream") and `MEM_LIVE_UNLOAD_ON_RECORD` — see "Live Notes"
- User vault resolved from a session cookie, `Authorization: Basic`, an access key, or proxy headers — see Authentication
- Sessions and access keys: `MEM_SESSION_DIR` (must be the bind mount, or a container rebuild logs everyone out) and `MEM_SESSION_SECURE` (adds `Secure` to the session cookie; only enable when the app is reached over HTTPS, since the process cannot detect the proxy's scheme and a `Secure` cookie on a plain-HTTP visit is silently dropped). `MEM_SESSION_SECRET` is no longer used to sign anything.
- Admin surface: `MEM_ADMIN_USER` names the one account that may reach the **Service** tab
  (model unload, backup/restore, reclassify, dedup, user management, consistency repair) — every
  one of those is vault-wide or server-wide rather than per-user, so they are gated on a single
  configured name rather than on "whoever is logged in". Empty (the default) means nobody is
  admin and the tab is not rendered at all. The UI hiding is UX: the endpoints enforce it with
  `_require_admin`, which answers 403 with a reason. `GET /api/status` and `/api/status/stream`
  deliberately stay open to every signed-in user — they are read-only monitoring feeding the
  sidebar status widget — and only `POST /api/status/models/unload` needs the admin.
- **The Service tab has three sub-tabs — Users, Models, Data — and they are a UX split only.** One
  `{% if IS_ADMIN %}` wraps the tab button, the page and all three panels; the gate is
  `_require_admin` on every handler. **Do not wrap a sub-tab in its own `{% if IS_ADMIN %}`**: it
  would read as if the panels were separately protected, and a panel that renders for a
  non-admin is a defect the endpoint guard makes obvious only after the fact.
- **A user is three stores, and only one of them is editable.** `credentials` (registered
  signups), `google_identities` (a vault created by a first Google sign-in) and the operator's
  `htpasswd` file. They produce **three different half-worked operations**, which is why
  `_user_table` returns `can_manage` and `can_delete` separately rather than one flag:
  - registered signup — suspend **and** delete;
  - Google-only — **no** credentials row, so there is no `disabled_at` to set and Disable
    404s, while delete still works because it removes the identity link too;
  - htpasswd — neither, and the reason is *not* "no password": the file is mounted `:ro`,
    so a suspend would close the password path and leave the `htpasswd` path working. `manage_note`
    names which of the two reasons applies, because a row with no button and no reason is the
    one an operator cannot act on.
  **A single `can_manage` boolean shipped this wrong** — it offered Disable on a Google-only
  vault and the route answered 404. The review that caught it is why the flag is now split, and
  `test_auth_guard.UserTableTests` pins each case.
- **Deleting an account removes four things and keeps a fifth.** Credentials row, Google identity,
  every access key, every session — **removed**; the vault records — **kept**, and the
  response says so (`vault_records_kept`). All four are removed because they are independent
  credentials: `/mcp` accepts *only* an access key, so dropping the password row alone would
  leave a client reading a vault whose account no longer exists. Two deletions are refused
  outright — the configured `MEM_ADMIN_USER` and the caller's own account — because either leaves the
  deployment with no admin and the only way back is an env edit plus a restart.
- **`enable_credentials` exists because `disable_credentials` had no inverse.** Its
  `AND disabled_at IS NOT NULL` guard is load-bearing twice: without it a re-enable bumps
  `updated_at` on an account that was never disabled, so "last changed" tracks how often
  somebody looked at the table.
- **The consistency checks and repairs return what they log.** `run_consistency_checks`,
  `run_diary_consistency_checks`, `fix_diary_entries` and `sync_orphans` were boot-only and
  log-only, so a graph/vector mismatch was discoverable only by reading `memory-vault.log` on
  the host. Each now returns a report dict **collected alongside the existing log lines**, never
  instead of them ” a version that replaced the logging would lose the boot-time trail for
  no reason. `sync_orphans`'s return goes **after** its summary logging; putting it before left
  three log lines dead.
- **A skipped check is not a clean check.** All four report `{"ok": False, "skipped": ...}`
  when the database is unavailable, and `renderConsistency` prints the skip rather than
  "the stores agree" ” which would be the one thing it could say that is untrue.
- Registration: `MEM_REGISTRATION_ENABLED` (default 0, and it should stay 0 — a route that creates accounts is something an operator turns on). The two methods have their own further requirements: email/password needs `MEM_SMTP_*`, Google needs `GOOGLE_CLIENT_ID` **and** `GOOGLE_CLIENT_SECRET`. Each is checked separately, so turning the flag on is not the same as having a usable form.
- Outbound mail: `MEM_SMTP_HOST`, `MEM_SMTP_PORT` (587), `MEM_SMTP_USER`, `MEM_SMTP_PASSWORD`, `MEM_SMTP_FROM`, `MEM_SMTP_STARTTLS` (default 1) and `MEM_SMTP_TIMEOUT` (20s). `smtp_configured()` needs only host and From, because those are what a signup attempt must have to be worth offering a form at all.
- Sharing: `MEM_SHARING_ENABLED` (default 0), `MEM_SHARE_LINK_TTL_DAYS` (30, blank/0 = never expires), `MEM_SHARE_MAX_RECIPIENTS` (50), `MEM_AUDIT_KEEP_DAYS` (90), `MEM_AUDIT_DB` (default `<dirname MEM_SESSION_DIR>/audit.db`) and `MEM_AUDIT_LOG_OWN` (default 0 — logging an owner's own reads is chatty and adds nothing an owner cannot see in the feed). See "Project / Context Sharing" above.
- Google sign-in (OAuth 2.0 redirect): `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET`, plus the callback `{BASE_URL}/api/auth/google/callback` registered in Google Cloud. **Both are required** — the secret is what makes the code redemption confidential. Note `test_env_wiring._DECL` had to grow a `GOOGLE_[A-Z0-9_]+` branch: without it a documented `GOOGLE_*` variable silently escapes the "every documented variable reaches the container" test, which is the same class of quiet as an unwired knob.
- `BASE_URL` must include `/mcp` prefix when behind nginx

- `MEM_SHADOW_SCOPE_MODEL` (default empty = off): set it and every scope
  classification also asks that model the identical prompt/schema and logs
  `[shadow_scope] model=... primary=... shadow=...` with both verdicts
  name-resolved and context-guarded the same way. Log-only: it never
  changes the verdict and never raises. It is the trial mechanism for a
  challenger judgement model (see `docs/tiny-model-tests.md` "Shadow
  trial") — promote on shadow traffic, not on bench scores alone.
