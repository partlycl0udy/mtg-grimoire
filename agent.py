"""
agent.py
Orchestrates the full pipeline:
  1. Fetch all deck IDs for an Archidekt username
  2. Fetch full deck details for each deck
  3. Enrich each card with full Scryfall data
  4. Save one JSON file per deck to ./output/

Resume support: tracks completed decks in output/.progress.json
so interrupted runs automatically pick up where they left off.
"""

import json
import argparse
from pathlib import Path
from datetime import datetime, timezone

from archidekt_client import get_user_deck_ids, get_deck, extract_cards_from_deck
from scryfall_client import enrich_card_list, get_cache_stats, save_cache

from db_migrate import connect, init_schema, import_json_files, DEFAULT_DB


OUTPUT_DIR = Path(__file__).parent / "output"
PROGRESS_FILE = OUTPUT_DIR / ".progress.json"


def sanitize_filename(name: str) -> str:
    """Make a string safe to use as a filename."""
    safe = "".join(c if c.isalnum() or c in " -_" else "_" for c in name)
    return safe.strip().replace(" ", "_")[:80]


# ── Progress tracking ────────────────────────────────────────────────────────

def load_progress(username: str) -> dict:
    """Load progress file for this username, or return a fresh state."""
    if PROGRESS_FILE.exists():
        try:
            data = json.loads(PROGRESS_FILE.read_text(encoding="utf-8"))
            if data.get("username", "").lower() == username.lower():
                return data
        except Exception:
            pass
    return {"username": username, "completed": {}, "failed": {}}


def save_progress(state: dict):
    """Persist progress to disk."""
    PROGRESS_FILE.write_text(
        json.dumps(state, indent=2, ensure_ascii=False),
        encoding="utf-8"
    )


def mark_complete(state: dict, deck_id: int, deck_name: str, filepath: str, updated_at: str | None = None):
    state["completed"][str(deck_id)] = {
        "name": deck_name,
        "file": filepath,
        "completed_at": datetime.now(timezone.utc).isoformat(),
        "updatedAt": updated_at,
    }
    save_progress(state)


def mark_failed(state: dict, deck_id: int, error: str):
    existing = state["failed"].get(str(deck_id), {})
    attempts = existing.get("attempts", 0) + 1
    state["failed"][str(deck_id)] = {
        "error": error,
        "attempts": attempts,
        "last_attempt": datetime.now(timezone.utc).isoformat(),
    }
    save_progress(state)


def clear_failed(state: dict, deck_id: int):
    """Remove a deck from failed list (e.g. if it succeeds on retry)."""
    state["failed"].pop(str(deck_id), None)
    save_progress(state)


# ── Main pipeline ────────────────────────────────────────────────────────────

def process_user(username: str, force: bool = False):
    """
    Full pipeline for a given Archidekt username.
    Automatically skips already-completed decks unless --force is passed.
    """
    OUTPUT_DIR.mkdir(exist_ok=True)

    # Load progress
    state = load_progress(username)
    completed_ids = set(int(k) for k in state["completed"])
    failed_ids = set(int(k) for k in state["failed"])

    if force:
        print("  [--force] Clearing all progress, re-fetching everything")
        state = {"username": username, "completed": {}, "failed": {}}
        save_progress(state)
        completed_ids = set()
        failed_ids = set()

    # Step 1: Discover decks
    print(f"\n{'='*60}")
    print(f"Step 1: Discovering decks for user '{username}'")
    print(f"{'='*60}")
    deck_infos = get_user_deck_ids(username)

    if not deck_infos:
        print(f"\nNo decks found for '{username}'. Check the username and that decks are public.")
        return

    # Determine what to skip vs process
    stale = []
    to_process = []
    to_skip_ids = []

    for info in deck_infos:
        did = info["id"]
        remote_updated = info["updatedAt"]
        if did in completed_ids:
            stored_updated = state["completed"].get(str(did), {}).get("updatedAt")
            if remote_updated and stored_updated and remote_updated == stored_updated:
                to_skip_ids.append(did)
            else:
                stale.append(info)  # completed before but now out of date
        else:
            to_process.append(info)

    all_ids = [i["id"] for i in deck_infos]
    to_retry_ids = failed_ids & set(all_ids)

    print(f"\nFound {len(deck_infos)} deck(s) total")
    if to_skip_ids:
        print(f"  Skipping {len(to_skip_ids)} already up-to-date: {sorted(to_skip_ids)}")
    if stale:
        print(f"  Re-processing {len(stale)} stale (updated since last run): {sorted(i['id'] for i in stale)}")
    if to_retry_ids:
        print(f"  Retrying {len(to_retry_ids)} previously failed: {sorted(to_retry_ids)}")

    to_process = stale + to_process  # stale first, then new

    if not to_process:
        print("\nAll decks already up-to-date! Use --force to re-fetch everything.")
        return
    print(f"  Processing {len(to_process)} deck(s)")

    # Step 2: Fetch and enrich each remaining deck
    session_success = 0
    session_failed = 0

    for i, info in enumerate(to_process, 1):
        deck_id = info["id"]
        remote_updated = info["updatedAt"]
        print(f"\n{'='*60}")
        print(f"Step 2: Find Enrichment opportunities {i}/{len(to_process)} (ID: {deck_id})")
        print(f"{'='*60}")

        try:
            raw_deck = get_deck(deck_id)

            deck_name = raw_deck.get("name", f"deck_{deck_id}")
            deck_format = raw_deck.get("deckFormat", "Unknown")
            description = raw_deck.get("description", "")
            owner = raw_deck.get("owner", {}).get("username", username)

            print(f"  Deck: '{deck_name}' | Format: {deck_format} | Owner: {owner}")

            cards = extract_cards_from_deck(raw_deck)
            print(f"  Cards in deck: {len(cards)}")

            enriched_cards = enrich_card_list(cards)

            deck_output = {
                "deck_id": deck_id,
                "deck_name": deck_name,
                "format": deck_format,
                "description": description,
                "owner": owner,
                "source_url": f"https://archidekt.com/decks/{deck_id}",
                "card_count": sum(c["quantity"] for c in enriched_cards),
                "unique_cards": len(enriched_cards),
                "cards": enriched_cards,
            }

            filename = f"{deck_id}_{sanitize_filename(deck_name)}.json"
            filepath = OUTPUT_DIR / filename
            with open(filepath, "w", encoding="utf-8") as f:
                json.dump(deck_output, f, indent=2, ensure_ascii=False)

            print(f"  Saved -> output/{filename}")
            mark_complete(state, deck_id, deck_name, str(filepath), updated_at=remote_updated)
            clear_failed(state, deck_id)
            session_success += 1

        except Exception as e:
            print(f"  ERROR processing deck {deck_id}: {e}")
            mark_failed(state, deck_id, str(e))
            session_failed += 1

    # Summary
    print(f"\n{'='*60}")
    print("DONE")
    print(f"{'='*60}")
    cache_stats = get_cache_stats()
    total_completed = len(state["completed"])
    total_failed = len(state["failed"])

    print(f"This run:         {session_success} succeeded, {session_failed} failed")
    print(f"All time:         {total_completed}/{len(deck_infos)} decks complete")
    print(f"Scryfall cache:   {cache_stats['found']} found, {cache_stats['not_found']} not found")
    print(f"Output directory: {OUTPUT_DIR.resolve()}")

    if total_failed:
        print(f"\nDecks still failing ({total_failed}) — will retry automatically next run:")
        for did, info in state["failed"].items():
            print(f"  - Deck {did} (attempts: {info['attempts']}): {info['error']}")

    if total_completed < len(deck_infos):
        remaining = len(deck_infos) - total_completed
        print(f"\n{remaining} deck(s) remaining — just re-run to continue.")

    save_cache()

    print(f"\n{'='*60}")
    print("Step 3: Importing enriched decks into SQLite database")
    print(f"{'='*60}")

    conn = connect(DEFAULT_DB)
    init_schema(conn, wipe=False)
    import_json_files(conn, OUTPUT_DIR)
    conn.close()
    
    print(f"\n{'='*60}")
    print("ALL PROCESSING COMPLETED")
    print(f"{'='*60}")


def main():
    parser = argparse.ArgumentParser(
        description="Fetch and enrich Archidekt decks with Scryfall data. Resumes automatically on re-run."
    )
    parser.add_argument(
        "username",
        help="Archidekt username whose public decks you want to fetch"
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Ignore progress cache and re-fetch all decks from scratch"
    )
    args = parser.parse_args()

    process_user(args.username, force=args.force)


if __name__ == "__main__":
    main()