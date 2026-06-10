"""
fetch_rulings.py
Reads rulings_uri from the cards table, fetches rulings from Scryfall
for any oracle_id not yet in the rulings table, and populates it.

Safe to re-run — skips cards whose oracle_id already has rulings,
and uses INSERT OR IGNORE to avoid duplicates.

Usage:
    python fetch_rulings.py                   # uses ./mtg.db
    python fetch_rulings.py --db custom.db    # use a different DB file
    python fetch_rulings.py --refresh         # re-fetch all, not just gaps
"""

import time
import argparse
import sqlite3
import requests
from pathlib import Path
from datetime import datetime, timezone

DEFAULT_DB     = Path(__file__).parent / "mtg.db"
REQUEST_DELAY  = 0.15   # Scryfall asks for max ~10 req/sec
MAX_RETRIES    = 5


# ── Helpers ───────────────────────────────────────────────────────────────────

def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


# ── Scryfall fetch ────────────────────────────────────────────────────────────

def _get(url: str) -> requests.Response | None:
    """GET with delay, retries, and exponential backoff on 429."""
    time.sleep(REQUEST_DELAY)

    for attempt in range(MAX_RETRIES):
        try:
            resp = requests.get(
                url,
                headers={"User-Agent": "ArchidektDeckAgent/1.0 (personal enrichment tool)"},
                timeout=30,
            )

            if resp.status_code == 429:
                wait = 2 ** attempt
                print(f"  [Scryfall] Rate limited — waiting {wait}s...")
                time.sleep(wait)
                continue

            return resp

        except (requests.ConnectionError, requests.Timeout):
            wait = 2 ** attempt
            print(f"  [Scryfall] Connection issue — retrying in {wait}s...")
            time.sleep(wait)

    print(f"  [Scryfall] Giving up on {url} after {MAX_RETRIES} attempts")
    return None


def fetch_rulings(rulings_uri: str) -> list[dict]:
    """
    Fetch rulings from a Scryfall rulings URI.
    Returns a list of ruling dicts, or empty list on failure.
    """
    resp = _get(rulings_uri)
    if not resp or resp.status_code != 200:
        return []

    data = resp.json()
    return data.get("data", [])


# ── DB helpers ────────────────────────────────────────────────────────────────

def get_cards_needing_rulings(conn: sqlite3.Connection, refresh: bool) -> list[sqlite3.Row]:
    """
    Returns cards that have a rulings_uri but whose oracle_id
    has no entries in the rulings table yet (unless --refresh).
    """
    if refresh:
        # Re-fetch everything that has a rulings_uri
        return conn.execute("""
            SELECT DISTINCT oracle_id, rulings_uri
            FROM cards
            WHERE rulings_uri IS NOT NULL
              AND oracle_id   IS NOT NULL
        """).fetchall()
    else:
        # Only fetch gaps — oracle_ids not yet in rulings table
        return conn.execute("""
            SELECT DISTINCT c.oracle_id, c.rulings_uri
            FROM cards c
            WHERE c.rulings_uri IS NOT NULL
              AND c.oracle_id   IS NOT NULL
              AND NOT EXISTS (
                  SELECT 1 FROM rulings r
                  WHERE r.oracle_id = c.oracle_id
              )
        """).fetchall()


def upsert_rulings(conn: sqlite3.Connection, oracle_id: str, rulings: list[dict]) -> int:
    """
    Insert rulings for a given oracle_id.
    Uses INSERT OR IGNORE so re-runs don't duplicate.
    Returns number of rows inserted.
    """
    inserted = 0
    for ruling in rulings:
        cursor = conn.execute("""
            INSERT OR IGNORE INTO rulings (oracle_id, source, published_at, comment)
            VALUES (?, ?, ?, ?)
        """, (
            oracle_id,
            ruling.get("source"),
            ruling.get("published_at"),
            ruling.get("comment"),
        ))
        inserted += cursor.rowcount

    return inserted


def clear_rulings(conn: sqlite3.Connection, oracle_id: str):
    """Delete existing rulings for an oracle_id before re-fetching."""
    conn.execute("DELETE FROM rulings WHERE oracle_id = ?", (oracle_id,))


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Fetch card rulings from Scryfall into the DB.")
    parser.add_argument("--db",      default=str(DEFAULT_DB), help="Path to SQLite database file")
    parser.add_argument("--refresh", action="store_true",     help="Re-fetch all rulings, not just gaps")
    args = parser.parse_args()

    db_path = Path(args.db)
    if not db_path.exists():
        print(f"Database not found: {db_path.resolve()}")
        return

    print(f"\nDatabase : {db_path.resolve()}")
    print(f"Mode     : {'refresh all' if args.refresh else 'fill gaps only'}\n")

    conn  = connect(db_path)
    cards = get_cards_needing_rulings(conn, refresh=args.refresh)

    if not cards:
        print("  Nothing to do — all cards with rulings_uri already have rulings.")
        conn.close()
        return

    print(f"  {len(cards)} card(s) to fetch rulings for...\n")

    total_fetched  = 0
    total_inserted = 0
    total_empty    = 0
    total_failed   = 0

    for i, row in enumerate(cards, 1):
        oracle_id   = row["oracle_id"]
        rulings_uri = row["rulings_uri"]

        if i % 25 == 0 or i == len(cards):
            print(f"  Progress: {i}/{len(cards)}...")

        rulings = fetch_rulings(rulings_uri)

        if rulings is None:
            total_failed += 1
            continue

        if not rulings:
            # Card has no rulings — insert a sentinel so we don't re-fetch it
            # on every run. A single row with null source/comment marks it as
            # "checked but empty."
            conn.execute("""
                INSERT OR IGNORE INTO rulings (oracle_id, source, published_at, comment)
                VALUES (?, 'none', NULL, NULL)
            """, (oracle_id,))
            conn.commit()
            total_empty += 1
            continue

        if args.refresh:
            clear_rulings(conn, oracle_id)

        inserted = upsert_rulings(conn, oracle_id, rulings)
        conn.commit()

        total_fetched  += 1
        total_inserted += inserted

    print(f"""
  Done.
    Cards with rulings : {total_fetched}
    Rulings inserted   : {total_inserted}
    Cards with no rulings (marked) : {total_empty}
    Failed fetches     : {total_failed}
    """)

    conn.close()


if __name__ == "__main__":
    main()