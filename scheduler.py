"""
scheduler.py
Keeps the database fresh on a rolling schedule.

Jobs:
  - Sync decks      Every 6 hours   — check Archidekt for updated decks per user
  - Price refresh   Every 24 hours  — re-fetch Scryfall data for cards with stale prices
  - DB vacuum       Every 7 days    — VACUUM + integrity check to keep SQLite lean on the Pi

Usage:
    python scheduler.py                        # run with default schedule
    python scheduler.py --users alice bob      # only sync these users
    python scheduler.py --run-now sync         # trigger a job immediately and exit
    python scheduler.py --run-now prices
    python scheduler.py --run-now vacuum
"""
# Change get_card_by_printing to get_card_by_name
from scryfall_client import get_card_by_name, save_cache, load_cache
import time
import sqlite3
import argparse
import schedule
import json
from pathlib import Path
from datetime import datetime, timezone, timedelta
from agent import process_user
from db_migrate import connect, init_schema, upsert_card, DEFAULT_DB

DB_PATH    = DEFAULT_DB
OUTPUT_DIR = Path(__file__).parent / "output"

# How old a card's price data can be before we refresh it
PRICE_STALE_DAYS = 1


# ── Logging ───────────────────────────────────────────────────────────────────

def log(msg: str):
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    print(f"[{ts}] {msg}")


# ── Job: Sync decks ───────────────────────────────────────────────────────────

def job_sync_decks(usernames: list[str]):
    log(f"=== SYNC DECKS — {len(usernames)} user(s) ===")
    for username in usernames:
        try:
            log(f"  Syncing '{username}'...")
            process_user(username)
            log(f"  '{username}' sync complete")
        except Exception as e:
            log(f"  ERROR syncing '{username}': {e}")

    # After syncing, re-import updated JSON files into DB
    try:
        log("  Re-importing JSON output into database...")
        conn = connect(DB_PATH)
        from db_migrate import import_json_files
        import_json_files(conn, OUTPUT_DIR)
        conn.close()
        log("  Database updated")
    except Exception as e:
        log(f"  ERROR importing to DB: {e}")


# ── Job: Refresh stale prices ─────────────────────────────────────────────────

def job_refresh_prices():
    """
    Re-fetch Scryfall data for any card whose cached_at is older than PRICE_STALE_DAYS.
    Updates both the SQLite cards table and the scryfall_cache.json.
    """
    log("=== PRICE REFRESH ===")
    load_cache()

    conn = connect(DB_PATH)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=PRICE_STALE_DAYS)).isoformat()
    print(conn.execute("PRAGMA table_info(deck_cards)").fetchall())
    stale = conn.execute("""
        SELECT DISTINCT
            scryfall_id,
            name,
            edition_code,
            collector_number
        FROM cards
        WHERE cached_at IS NULL OR cached_at < ?
        ORDER BY cached_at ASC
    """, (cutoff,)).fetchall()


    if not stale:
        log("  All prices up to date")
        conn.close()
        return

    log(f"  {len(stale)} card(s) with stale prices")
    refreshed = 0
    failed    = 0

    for row in stale:
        try:
            data = get_card_by_name(
                row["name"],
                row["edition_code"] or "",
            )
            if data:
                upsert_card(conn, data, row["edition_code"], row["collector_number"])
                refreshed += 1
        except Exception as e:
            log(f"  WARN: could not refresh '{row['name']}' [{row['edition_code']}]: {e}")
            failed += 1

    conn.commit()
    conn.close()
    save_cache()
    log(f"  Refreshed {refreshed} cards, {failed} failed")


# ── Job: Vacuum ───────────────────────────────────────────────────────────────

def job_vacuum():
    """
    SQLite VACUUM reclaims space from deleted rows and defragments the file.
    Important on a Pi with a small SD card — deleted decks/cards leave dead pages otherwise.
    Also runs integrity_check so we know the DB is healthy.
    """
    log("=== DB VACUUM ===")
    conn = connect(DB_PATH)

    result = conn.execute("PRAGMA integrity_check").fetchone()
    if result[0] != "ok":
        log(f"  WARNING: integrity_check returned: {result[0]}")
    else:
        log("  Integrity check: OK")

    size_before = DB_PATH.stat().st_size / 1024 / 1024
    conn.execute("VACUUM")
    conn.commit()
    conn.close()
    size_after = DB_PATH.stat().st_size / 1024 / 1024

    log(f"  VACUUM complete: {size_before:.2f}MB → {size_after:.2f}MB")


# ── Schedule setup ────────────────────────────────────────────────────────────

def run_scheduler(usernames: list[str]):
    log("Starting scheduler...")
    log(f"  Users      : {usernames}")
    log(f"  Sync       : every 6 hours")
    log(f"  Prices     : every 24 hours")
    log(f"  Vacuum     : every Sunday at 03:00 UTC")

    schedule.every(6).hours.do(job_sync_decks, usernames=usernames)
    schedule.every(24).hours.do(job_refresh_prices)
    schedule.every().sunday.at("03:00").do(job_vacuum)

    # Run sync immediately on startup so the DB is fresh right away
    log("Running initial sync on startup...")
    job_sync_decks(usernames)

    log("Scheduler running. Press Ctrl+C to stop.")
    while True:
        schedule.run_pending()
        time.sleep(60)


# ── Entry point ───────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="MTG deck sync scheduler.")
    parser.add_argument(
        "--users", nargs="+", metavar="USERNAME",
        help="Archidekt usernames to sync (space-separated)"
    )
    parser.add_argument(
        "--run-now", choices=["sync", "prices", "vacuum"],
        help="Run a specific job immediately and exit"
    )
    parser.add_argument(
        "--db", default=str(DEFAULT_DB),
        help="Path to SQLite database"
    )
    args = parser.parse_args()

    global DB_PATH
    DB_PATH = Path(args.db)

    # Make sure DB exists and has schema
    conn = connect(DB_PATH)
    init_schema(conn)
    conn.close()

    # Resolve usernames — fall back to users already in the DB
    usernames = args.users
    if not usernames:
        conn = connect(DB_PATH)
        rows = conn.execute("SELECT username FROM users").fetchall()
        conn.close()
        usernames = [r["username"] for r in rows]

    if not usernames and args.run_now != "vacuum":
        print("No users specified and none found in the database.")
        print("Pass --users <username> to add users.")
        return

    if args.run_now == "sync":
        job_sync_decks(usernames)
    elif args.run_now == "prices":
        job_refresh_prices()
    elif args.run_now == "vacuum":
        job_vacuum()
    else:
        run_scheduler(usernames)


if __name__ == "__main__":
    main()