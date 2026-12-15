"""
reindex_diary_keywords.py – Backfill keyword extraction for existing diary entries.

Usage:
    python reindex_diary_keywords.py [OPTIONS]

Options:
    -u / --user USER_ID     Reindex only this user (default: all users)
    -f / --force            Re-extract even if keywords already exist
    -d / --dry-run          Show what would be processed, make no changes
    -c / --concurrency N    Max parallel LLM calls (default: 3)
    --env FILE              Load environment from .env file (default: .env)

Examples:
    python reindex_diary_keywords.py
    python reindex_diary_keywords.py -u memories --force
    python reindex_diary_keywords.py --dry-run
"""

import asyncio
import argparse
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
for _sub in ("core", "domain", "api"):
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src", "mem_mcp", _sub))
import time
import json
from pathlib import Path

# ---------------------------------------------------------------------------
# Bootstrap: load .env before importing common/diary_manager
# ---------------------------------------------------------------------------

def _load_env(env_file: str) -> None:
    p = Path(env_file)
    if not p.exists():
        return
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _get_all_users(neo4j_driver) -> list:
    """Return every user_id that has at least one DiaryEntry in Neo4j."""
    with neo4j_driver.session() as s:
        res = s.run("MATCH (d:DiaryEntry) RETURN DISTINCT d.userId AS uid")
        return [r["uid"] for r in res if r["uid"]]


async def _fetch_entries_neo4j(neo4j_driver, user_id: str) -> list:
    """Fetch id, name, content, timestamp for all diary entries of a user."""
    with neo4j_driver.session() as s:
        res = s.run(
            """
            MATCH (d:DiaryEntry {userId: $userId})
            RETURN d.id AS id, d.name AS name, d.content AS content,
                   d.timestamp AS timestamp, d.keywords AS keywords
            ORDER BY d.timestamp ASC
            """,
            userId=user_id,
        )
        return [dict(r) for r in res]


async def _fetch_qdrant_payload(qdrant, entry_id: str, collection: str) -> dict:
    """Fetch the current Qdrant payload for a single point."""
    result = await qdrant.retrieve(
        collection_name=collection,
        ids=[entry_id],
        with_payload=True,
        with_vectors=False,
    )
    if result:
        return result[0].payload
    return {}


async def _chunk_family(qdrant, entry_id: str, collection: str) -> list:
    """Every Qdrant point belonging to a diary entry (see ``chunking.py``).

    A long entry is stored as one point per chunk and chunk 0 keeps the entry id.
    Keywords must reach all of them, because they are read off the payload at
    query time to boost a vector hit — a chunk missing them is a chunk that
    cannot be found by its own keywords.
    """
    from qdrant_client.models import Filter, FieldCondition, MatchValue

    ids = [str(entry_id)]
    offset = None
    while True:
        points, offset = await qdrant.scroll(
            collection_name=collection,
            scroll_filter=Filter(must=[
                FieldCondition(key="parentId", match=MatchValue(value=str(entry_id)))
            ]),
            limit=256,
            offset=offset,
            with_payload=False,
            with_vectors=False,
        )
        for point in points:
            pid = str(point.id)
            if pid not in ids:
                ids.append(pid)
        if offset is None:
            break
    return ids


async def _patch_entry(qdrant, neo4j_driver, entry: dict, keywords: list, collection: str, dry_run: bool) -> None:
    """Write extracted keywords back to Qdrant payload and Neo4j node."""
    if dry_run:
        return

    entry_id = entry["id"]

    # --- Qdrant: fetch existing payload, merge keywords, upsert ---
    existing_payload = await _fetch_qdrant_payload(qdrant, entry_id, collection)
    metadata_payload = {}
    if existing_payload:
        updated_payload = dict(existing_payload)
        existing_meta = updated_payload.get("metadata") or {}
        if isinstance(existing_meta, str):
            try:
                import json
                existing_meta = json.loads(existing_meta)
            except Exception:
                existing_meta = {}
        metadata_payload = dict(existing_meta)
        metadata_payload["keywords"] = ", ".join(keywords)

        # Chunk 0 carries the existing metadata; every point of the family needs
        # the same keywords, so the patch is addressed to the whole family.
        await qdrant.set_payload(
            collection_name=collection,
            payload={
                "keywords": keywords,
                "metadata": metadata_payload
            },
            points=await _chunk_family(qdrant, entry_id, collection),
        )

    # --- Neo4j: set d.keywords and d.metadata ---
    with neo4j_driver.session() as s:
        import json
        res = s.run("MATCH (d:DiaryEntry {id: $id}) RETURN d.metadata as metadata", id=entry_id)
        single = res.single()
        existing_meta = {}
        if single and single["metadata"]:
            raw_m = single["metadata"]
            existing_meta = json.loads(raw_m) if isinstance(raw_m, str) else (raw_m or {})
        
        metadata_payload = dict(existing_meta)
        metadata_payload["keywords"] = ", ".join(keywords)

        s.run(
            """
            MATCH (d:DiaryEntry {id: $id})
            SET d.keywords = $keywords, d.metadata = $metadata
            """,
            id=entry_id,
            keywords=keywords,
            metadata=json.dumps(metadata_payload),
        )


async def _process_entry(sem: asyncio.Semaphore, qdrant, neo4j_driver,
                         entry: dict, collection: str,
                         force: bool, dry_run: bool) -> dict:
    """Process a single entry: extract keywords and patch storage."""
    from diary_manager import extract_diary_keywords

    existing_kws = entry.get("keywords")
    has_keywords = bool(existing_kws)

    if has_keywords and not force:
        return {"id": entry["id"], "status": "skipped", "keywords": existing_kws}

    name = entry.get("name") or ""
    content = entry.get("content") or ""

    async with sem:
        t0 = time.monotonic()
        keywords = await extract_diary_keywords(name, content)
        elapsed = time.monotonic() - t0

    if not dry_run:
        await _patch_entry(qdrant, neo4j_driver, entry, keywords, collection, dry_run)

    return {
        "id": entry["id"],
        "status": "extracted" if not dry_run else "dry-run",
        "keywords": keywords,
        "elapsed": round(elapsed, 2),
    }


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

async def main(args: argparse.Namespace) -> None:
    _load_env(args.env)

    # Import after env is loaded
    from common import get_qdrant, get_neo4j, wait_for_service, OLLAMA_URL, DIARY_COLLECTION

    print(f"Connecting to services…")
    if not wait_for_service(OLLAMA_URL, label="Ollama"):
        print("ERROR: Ollama is not reachable. Make sure the stack is running.", file=sys.stderr)
        sys.exit(1)

    qdrant = await get_qdrant()
    neo4j_driver = get_neo4j()
    if not qdrant or not neo4j_driver:
        print("ERROR: Could not connect to Qdrant or Neo4j.", file=sys.stderr)
        sys.exit(1)

    # Determine users to process
    if args.user:
        users = [args.user]
    else:
        users = await _get_all_users(neo4j_driver)
        if not users:
            print("No diary entries found.")
            return

    print(f"Users to process: {users}")
    if args.dry_run:
        print("DRY RUN — no changes will be written.")
    print()

    sem = asyncio.Semaphore(args.concurrency)
    grand_total = grand_extracted = grand_skipped = 0

    for user_id in users:
        entries = await _fetch_entries_neo4j(neo4j_driver, user_id)
        total = len(entries)
        print(f"[{user_id}] {total} entries found")

        if total == 0:
            continue

        to_process = [e for e in entries if not e.get("keywords") or args.force]
        will_skip = total - len(to_process)
        print(f"[{user_id}] {len(to_process)} to extract  |  {will_skip} already tagged (use --force to redo)")

        tasks = [
            _process_entry(sem, qdrant, neo4j_driver, entry, DIARY_COLLECTION, args.force, args.dry_run)
            for entry in entries
        ]

        extracted = 0
        skipped = 0
        errors = 0
        t_start = time.monotonic()

        results = await asyncio.gather(*tasks, return_exceptions=True)
        for i, res in enumerate(results):
            entry = entries[i]
            ts = entry.get("timestamp", "")[:10]
            name = (entry.get("name") or "")[:60]

            if isinstance(res, Exception):
                print(f"  ERROR  {ts}  {name!r}  — {res}")
                errors += 1
            elif res["status"] == "skipped":
                skipped += 1
            else:
                kw_str = ", ".join(res.get("keywords") or [])
                elapsed = res.get("elapsed", 0)
                print(f"  {'DRY ' if args.dry_run else ''}OK  {ts}  {name!r}  [{elapsed}s]  → {kw_str}")
                extracted += 1

        elapsed_total = time.monotonic() - t_start
        print(f"[{user_id}] Done: {extracted} extracted, {skipped} skipped, {errors} errors  ({elapsed_total:.1f}s)\n")
        grand_total += total
        grand_extracted += extracted
        grand_skipped += skipped

    print(f"=== TOTAL: {grand_total} entries  |  {grand_extracted} extracted  |  {grand_skipped} skipped ===")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Backfill LLM keyword extraction for existing diary entries.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("-u", "--user", default="", help="Reindex only this user ID")
    parser.add_argument("-f", "--force", action="store_true", help="Re-extract even if keywords exist")
    parser.add_argument("-d", "--dry-run", action="store_true", help="Show plan without writing changes")
    parser.add_argument("-c", "--concurrency", type=int, default=3, help="Parallel LLM calls (default 3)")
    parser.add_argument("--env", default=".env", help="Path to .env file (default: .env)")
    return parser.parse_args()


if __name__ == "__main__":
    asyncio.run(main(parse_args()))
