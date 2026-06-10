"""
archidekt_client.py
Fetches a user's deck list and full deck details from Archidekt.
Strategy: Try the REST API first, fall back to HTML scraping.
"""

import time
import re
import requests
from bs4 import BeautifulSoup
from scryfall_client import get_card_by_name, enrich_card_list, load_cache, save_cache

# load scryfall cache on module import
load_cache()

BASE_URL = "https://archidekt.com"
API_BASE = f"{BASE_URL}/api"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; ArchidektDeckAgent/1.0)",
    "Accept": "application/json",
    "Referer": "https://archidekt.com/",
}

REQUEST_DELAY = 0.5  # seconds between requests, be polite


def _get(url, params=None):
    """GET with delay and error handling."""
    time.sleep(REQUEST_DELAY)
    resp = requests.get(url, headers=HEADERS, params=params, timeout=15)
    resp.raise_for_status()
    return resp


def get_user_deck_ids_via_api(username: str) -> list[dict]:
    """
    Try to get all deck IDs for a user via the Archidekt API.
    Returns a list of integer deck IDs, or raises on failure.

    NOTE: The API's 'count' field is hardcapped at 1000 and not reliable.
    We detect the last page by checking for a partial page (len < pageSize).
    """
    deck_ids = []
    seen_ids = set()
    page = 1
    page_size = 100

    print(f"[Archidekt API] Fetching deck list for user: {username}")
    print(f"  (API count field is unreliable — using partial-page detection)")

    while True:
        params = {
            "ownerUsername": username,
            "pageSize": page_size,
            "page": page,
            "orderBy": "-createdAt",
        }
        resp = _get(f"{API_BASE}/decks/v3/", params=params)
        data = resp.json()

        results = data.get("results", [])
        if not results:
            print(f"  Page {page}: empty — done")
            break

        new_this_page = 0
        private_this_page = 0
        for deck in results:
            did = deck["id"]
            is_private = deck.get("private", False) or deck.get("unlisted", False)
            if is_private:
                private_this_page += 1
                
            if did not in seen_ids:
                seen_ids.add(did)
                deck_ids.append({
                    "id": did,
                    "updatedAt": deck.get("updatedAt"),
                })
                new_this_page += 1

        privacy_note = f" ({private_this_page} private/unlisted)" if private_this_page else ""
        print(f"  Page {page}: +{new_this_page} decks{privacy_note} (total so far: {len(deck_ids)})")

        # A partial page means we're on the last page
        if len(results) < page_size:
            print(f"  Partial page ({len(results)} < {page_size}) — reached end of deck list")
            break

        # Safety: if we got only dupes, stop to avoid infinite loop
        if new_this_page == 0:
            print(f"  No new decks on page {page} — stopping")
            break

        page += 1

    return deck_ids


def get_user_deck_ids_via_scraping(username: str) -> list[dict]:
    print(f"[Archidekt Scrape] Falling back to browser scraping for: {username}")

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("  [Scrape] Playwright not installed. Run: pip install playwright && playwright install chromium")
        return []

    deck_ids = []
    url = f"{BASE_URL}/u/{username}#decks"
    pattern = re.compile(r"/decks/(\d+)/")
    seen = set()

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()

            print(f"  [Scrape] Loading {url} ...")
            page.goto(url, wait_until="networkidle", timeout=30000)

            # Wait for deck links to actually render
            page.wait_for_selector("a[href*='/decks/']", timeout=15000)

            for a in page.query_selector_all("a[href*='/decks/']"):
                href = a.get_attribute("href") or ""
                match = pattern.search(href)
                if match:
                    deck_id = int(match.group(1))
                    if deck_id not in seen:
                        seen.add(deck_id)
                        deck_ids.append({"id": deck_id, "updatedAt": None})

            browser.close()

    except Exception as e:
        print(f"  [Scrape] Browser scraping failed: {e}")
        return []

    print(f"  Scraped {len(deck_ids)} deck IDs from profile page")
    return deck_ids


def get_user_deck_ids(username: str) -> list[dict]:
    try:
        deck_ids = get_user_deck_ids_via_api(username)
        if deck_ids:
            return deck_ids
        print("  API returned 0 decks — trying browser scrape fallback...")
    except Exception as e:
        print(f"  API failed ({type(e).__name__}: {e}) — trying browser scrape fallback...")

    results = get_user_deck_ids_via_scraping(username)
    if not results:
        print("  WARNING: Both API and scraping returned nothing. Check the username and network.")
    return results


def get_deck(deck_id: int) -> dict:
    """
    Fetch full deck details from the Archidekt API.
    Returns the raw JSON dict.
    """
    print(f"[Archidekt API] Fetching deck {deck_id}...")
    resp = _get(f"{API_BASE}/decks/{deck_id}/")
    return resp.json()


def extract_cards_from_deck(deck_data: dict) -> list[dict]:
    print(f"  [DEBUG] Top-level keys: {list(deck_data.keys())}")
    print(f"  [DEBUG] Raw cards array length: {len(deck_data.get('cards', []))}")
    cards = []
    skipped = 0
    for card_entry in deck_data.get("cards", []):
        try:
            qty = card_entry.get("quantity", 1)
            categories = card_entry.get("categories", [])
            category_name = categories[0] if categories else "Uncategorized"
            card_info = card_entry.get("card", {})
            oracle = card_info.get("oracleCard", {})
            name = oracle.get("name", "Unknown")
            edition_code = card_info.get("edition", {}).get("editioncode", None)

            cards.append({
                "quantity": qty,
                "category": category_name,
                "name": name,
                "edition_code": edition_code,
                "archidekt": card_entry,
            })
        except Exception as e:
            skipped += 1
            print(f"  Warning: could not parse card entry #{skipped}: {e}")
            print(f"    Raw entry: {card_entry}")  # ← add this
            continue

    if skipped:
        print(f"  ⚠️  Skipped {skipped} cards due to parse errors!")

    return cards