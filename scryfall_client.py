"""
scryfall_client.py
Fetches full card data from Scryfall for a given card name.
Respects Scryfall's rate limit with exponential backoff on 429s.
Caches results in memory to avoid duplicate lookups.
"""

import time
import requests
import json

SCRYFALL_API = "https://api.scryfall.com"
REQUEST_DELAY = 0.15
MAX_RETRIES = 5

_cache_by_id: dict[str, dict] = {}
_name_to_id: dict[str, str] = {}


# ── HTTP ──────────────────────────────────────────────────────────────────────

def _get(url, params=None):
    time.sleep(REQUEST_DELAY)

    for attempt in range(MAX_RETRIES):
        try:
            resp = requests.get(
                url,
                params=params,
                headers={"User-Agent": "ArchidektDeckAgent/1.0 (personal enrichment tool)"},
                timeout=30,
            )

            if resp.status_code == 429:
                wait = 2 ** attempt
                print(f"  [Scryfall] Rate limited — waiting {wait}s...")
                time.sleep(wait)
                continue

            return resp

        except (requests.ConnectionError, requests.Timeout, requests.exceptions.ReadTimeout):
            wait = 2 ** attempt
            print(f"  [Scryfall] Connection issue — retrying in {wait}s...")
            time.sleep(wait)

    raise Exception(f"Failed to GET {url}")


# ── Core Lookup ───────────────────────────────────────────────────────────────

def get_card_by_name(name: str, set_code: str | None = None) -> dict | None:
    cache_key = f"{name.lower().strip()}|{set_code.lower().strip()}" if set_code else name.lower().strip()

    # 🔍 Step 1: Safe cache lookup
    cid = _name_to_id.get(cache_key)

    if cid:
        cached = _cache_by_id.get(cid)
        if cached:
            return cached
        else:
            print(f"  [Scryfall] Cache desync for '{name}' — refetching...")
            _name_to_id.pop(cache_key, None)

    # ── Step 2: Fetch from API ────────────────────────────────────────────────
    data = None

    # Try set-specific first
    if set_code:
        try:
            resp = _get(f"{SCRYFALL_API}/cards/named", params={"exact": name, "set": set_code})
            if resp.status_code == 200:
                data = resp.json()
            elif resp.status_code == 404:
                print(f"  [Scryfall] No set match for '{name}' [{set_code}], falling back...")
        except Exception as e:
            print(f"  [Scryfall] Error on '{name}' [{set_code}]: {e}")
            return None  # 🚫 DO NOT CACHE FAILURE

    # Fallback: name only
    if not data:
        name_only_key = name.lower().strip()

        cid = _name_to_id.get(name_only_key)
        if cid:
            cached = _cache_by_id.get(cid)
            if cached:
                _name_to_id[cache_key] = cid
                save_cache()
                return cached

        try:
            resp = _get(f"{SCRYFALL_API}/cards/named", params={"exact": name})
        except Exception as e:
            print(f"  [Scryfall] Failed lookup for '{name}': {e}")
            return None

        if resp.status_code == 200:
            data = resp.json()
        elif resp.status_code == 404:
            print(f"  [Scryfall] Exact failed for '{name}', trying fuzzy...")
            try:
                resp2 = _get(f"{SCRYFALL_API}/cards/named", params={"fuzzy": name})
                if resp2.status_code == 200:
                    data = resp2.json()
            except Exception:
                pass

    if not data:
        return None  # 🚫 NEVER cache failure

    # ── Step 3: Store valid result ────────────────────────────────────────────
    cid = data.get("id")

    if cid:
        _cache_by_id[cid] = data
        _name_to_id[cache_key] = cid
        save_cache()

    return data


# ── Trim for JSON output ──────────────────────────────────────────────────────

def trim_scryfall_card(card: dict) -> dict | None:
    if card is None:
        return None

    image_uris = card.get("image_uris", {})
    trimmed_images = {k: image_uris[k] for k in ("normal", "art_crop") if k in image_uris}

    return {
        "id": card.get("id"),  # 🔥 REQUIRED for DB
        "oracle_id": card.get("oracle_id"),
        "name": card.get("name"),
        "image_uris": trimmed_images,
        "image_status": card.get("image_status"),
        "scryfall_uri": card.get("scryfall_uri"),
        "rulings_uri": card.get("rulings_uri"),
    }


# ── Enrichment ────────────────────────────────────────────────────────────────

def enrich_card_list(cards: list[dict]) -> list[dict]:
    unique_cards = list({
        (c["name"], c.get("edition_code")) for c in cards if c.get("name")
    })

    print(f"  [Scryfall] Enriching {len(unique_cards)} unique cards...")

    card_to_scryfall = {}

    for i, (name, set_code) in enumerate(unique_cards, 1):
        if i % 20 == 0 or i == len(unique_cards):
            print(f"    {i}/{len(unique_cards)} processed...")

        card_to_scryfall[(name, set_code)] = get_card_by_name(name, set_code=set_code)

    enriched = []
    for card in cards:
        key = (card.get("name"), card.get("edition_code"))
        enriched.append({
            **card,
            "scryfall": trim_scryfall_card(card_to_scryfall.get(key)),
        })

    return enriched


# ── Cache utils ───────────────────────────────────────────────────────────────

def get_cache_stats() -> dict:
    return {
        "total_cached": len(_cache_by_id),
        "found": len(_cache_by_id),
        "not_found": 0,
    }


CACHE_FILE = "scryfall_cache.json"


def load_cache():
    global _cache_by_id, _name_to_id
    try:
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            _cache_by_id = data.get("by_id", {})
            _name_to_id = data.get("name_to_id", {})
    except:
        _cache_by_id = {}
        _name_to_id = {}


def save_cache():
    with open(CACHE_FILE, "w", encoding="utf-8") as f:
        json.dump({
            "by_id": _cache_by_id,
            "name_to_id": _name_to_id
        }, f, indent=2)
