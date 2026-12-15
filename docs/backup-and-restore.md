# Backup, Restore & Maintenance Lock

> Moved from AGENTS.md (lean pass): the full account lives here; AGENTS.md keeps only the hard rules and a pointer. When a rule here changes, update this file and check the AGENTS.md stub still states it correctly.

## Backup & Restore

`mem-mcp/src/mem_mcp/api/backup.py` maintains **savepoints** under `BACKUP_DIR` (default `<dirname LOG_DIR>/backup`, i.e. `/app/backup` in Docker with `./mem-mcp-data/backup` bind-mounted there).

- A savepoint is a directory: `manifest.json`, `neo4j.jsonl.gz`, and one `qdrant-<collection>.snapshot.gz` per collection.
- **Ordering is load-bearing.** Qdrant is snapshotted *first*, then Neo4j is exported. A fact written in between then exists in Neo4j but not in the vector snapshot, and `sync_orphans()` re-embeds it. The reverse order strands a fact with no vector and nothing to rebuild it from.
- **Qdrant uses its own snapshot API**; the server-side copy is deleted after download so repeated runs cannot fill the volume. Restore is `DELETE` the collection then `PUT .../snapshots/upload`.
- **Qdrant snapshots are gzipped, and the restore path has two traps.** A chunked long record repeats its whole payload across every chunk, so the raw snapshot is mostly near-duplicate JSON — measured 3% of original on a repeating chunk family. Download streams through `gzip.GzipFile(fileobj=..., mtime=0)` (handed a file object, not a path, so the target's basename is not recorded in the header, and `mtime=0` so two exports of identical data are byte-identical and a diff is meaningful). On restore, `_open_snapshot()` decides by **filename suffix, not manifest version** — a version check would strand every savepoint taken before compression, and the suffix is the only thing on disk that cannot lie. `_upload_name()` **rebuilds** the multipart filename as `<collection>.snapshot` because Qdrant validates the extension and rejects `*.snapshot.gz` outright, after the collection has already been dropped.
- **Neo4j Community has no online backup** (`neo4j-admin database backup` is Enterprise; `dump`/`load` need the DB stopped), so the graph is exported over Bolt and replayed. Relationships resolve endpoints by **business key, never `elementId`** — elementIds are reassigned by any dump/load, so keying on them produces edges that point at nothing after a restore.
- **Temporal properties are type-tagged.** `_encode_value()` writes `{"__t": "datetime", "v": "<iso>"}`; the replay re-applies them with the matching Cypher constructor. Without this, a `ZonedDateTime` returns as a plain string and the corruption does not surface until something queries a date.
- Dynamic relationship types are rebuilt with `apoc.create.relationship()` (APOC is already required by compose).
- After a restore, `_reconcile_after_restore()` re-runs `sync_qdrant_scope()`, `restore_scope_links()` and `sync_orphans()` so the two stores agree again.
- **Savepoints are vault-wide, not per-user** — the Qdrant snapshot API is per-collection and the graph export is a full dump. The GUI session still gates who may trigger one.
- **The scheduler is an in-process task** started in the lifespan (`scheduled_backup_loop()`); the container has no Docker socket, no `neo4j-admin` and no APScheduler. A restart after the scheduled hour waits for the next day.
- **A scheduled run over an unchanged vault takes no savepoint.** `vault_fingerprint()` reads the newest `updatedAt` per label plus that label's count, plus the relationship total, and the loop compares it with the fingerprint stored in the newest *complete* `manifest.json`; on a match it logs `backup: skipped — no data change since the last savepoint` at INFO and continues, which also leaves retention untouched because no directory was created. Four things about it are deliberate. It is built on **`updatedAt` stamped at both ends of every write and every link**, because that is what makes a reclassify visible — it rewrites `FOR_CLIENT` / `IN_CONTEXT` edges without touching a content property — and stamping both endpoints means a same-count edge move still moves a stamp. The **counts ride in the same entry** because a delete stamps nothing, so only the count catches it. The **relationship total is read separately** as a second net. And an **unreadable fingerprint is empty and never matches** (`fingerprint_matches` returns False for either side empty), so a store that cannot be read takes the savepoint instead of silently skipping it — a backup that stops happening is the one failure nobody sees. The skip lives in `scheduled_backup_loop` only: `POST /api/backup/run` is an explicit request and `run_backup` never compares. Failed and incomplete savepoints are never used as the baseline (their manifest was written before the snapshot), and no "last checked" marker is carried across a restore — the comparison is recomputed each run, so a restore that lands older data simply takes the next savepoint. **Consequence for every new write path:** a write that does not stamp `updatedAt` is invisible to this check, so the vault can go unsaved indefinitely with nothing in the log to say so. The fingerprint used to hash node and relationship content instead; that was measured as excessive — one full scan of the graph per scheduled run — and replaced.
- **Savepoints are never watched on a timer.** The panel fetches once on initial load (deduped via `savepointsLoaded`/`savepointsInFlight`), again on manual refresh, and otherwise only while a job is actually in flight. `startBackupPolling()` arms a 2.5s interval; the first terminal state read calls `stopBackupPolling()`, so an idle vault makes no requests.
- **`renderBackupStatus()` must stay a pure renderer.** Completion side effects live in `applyBackupCompletion()`, reached only from `backupTick()` and guarded by `backupSettled`. A `render*` function that re-fetches its own input is a loop: `renderBackupStatus('done')` → `loadSavepoints()` → `renderBackupStatus('done')` … was measured issuing 500+ requests for a single finished backup.
- `prune_savepoints()` keeps the newest `MEM_BACKUP_KEEP` **complete** savepoints only, so a failed attempt is never promoted into the retention window.

### Maintenance lock and the vault move

`migrate_vault_user.py` is the one rewrite that takes **no** maintenance lock.
Every other job that rewrites the graph in bulk does — see the section below —
and the reason does not apply here: a vault move is operator-initiated and is
expected to be the only thing happening, and it takes a per-user lock for a user
whose lock the running server is not holding. What that costs is precise and
documented rather than fixed: the migration's completeness check compares exact
counts taken before the first write, so a `rechunk_unindexed_records()` or
`sync_orphans()` running against either vault mid-migration makes a healthy move
report dirty. Do not run the migration and those background passes at the same
time.

### Maintenance lock

`claim_maintenance()` / `release_maintenance()` in `common.py` are a per-user in-process mutex. Reclassification and backup/restore both rewrite large parts of the graph; running them together interleaves the writes. Every maintenance job takes the lock when it starts and releases it in a `finally` block, and the API answers `409` with a human-readable reason when it cannot.

The scheduled backup is the one exception: it is vault-wide, so there is no single user whose lock it could take. `scheduled_backup_loop()` calls `active_maintenance()` first and defers by `_RETRY_SECONDS` if any user holds the lock. Keep it that way — calling `run_backup()` directly from the scheduler would snapshot a graph mid-reclassify.
