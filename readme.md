# mtg-grimoire

A Magic: The Gathering deck intelligence pipeline that fetches decklists from Archidekt, enriches card data via Scryfall, and stores everything in a structured SQLite database — with an MCP layer in progress for AI-powered deck analysis.

---

## What it does

1. **Fetches** all public decklists for an Archidekt username
2. **Enriches** each card with full Scryfall data (oracle text, images, legalities, prices, EDHREC rank, salt score, combo IDs, and more)
3. **Exports** one structured JSON file per deck to `./output/`
4. **Imports** everything into a local SQLite database for querying and analysis
5. **Resumes automatically** — interrupted runs pick up where they left off

---

## Project structure

```
mtg-grimoire/
├── agent.py              # Orchestrates the full pipeline
├── archidekt_client.py   # Archidekt API client (with scraping fallback)
├── scryfall_client.py    # Scryfall API client with caching
├── db_migrate.py         # SQLite schema + JSON import
├── output/               # Per-deck enriched JSON files (gitignored)
└── mtg.db                # SQLite database (gitignored)
```

---

## Quickstart

### 1. Install dependencies

```bash
pip install -r requirements.txt
```

### 2. Install Playwright browser (scraping fallback only)

```bash
playwright install chromium
```

> Playwright is only used if the Archidekt API returns no results. For most users the API path is sufficient and Chromium won't be invoked.

### 3. Run the pipeline

```bash
python agent.py YOUR_ARCHIDEKT_USERNAME
```

Re-run any time to sync new or updated decks. Already up-to-date decks are skipped automatically.

### Options

```bash
python agent.py USERNAME --force    # Re-fetch all decks from scratch
python db_migrate.py --wipe         # Drop and rebuild the database only
python db_migrate.py --output PATH  # Import from a custom output directory
```

---

## Database schema

| Table        | Description                                                      |
|--------------|------------------------------------------------------------------|
| `users`      | Archidekt usernames and sync timestamps                          |
| `decks`      | Deck metadata (name, format, source URL, timestamps)             |
| `cards`      | Enriched card data keyed by Scryfall ID                          |
| `deck_cards` | Junction table linking cards to decks with quantity and category |
| `rulings`    | Card rulings keyed by oracle ID                                  |

### Cards table highlights

- Oracle text, mana cost, CMC, type line, colors, color identity
- Images (normal + art crop)
- Legalities across all formats
- Prices (multi-vendor via Archidekt)
- EDHREC rank and salt score
- Combo IDs (`combo_ids`, `potential_combos`, `two_card_combos`)
- Boolean flags: `is_game_changer`, `is_extra_turns`, `is_tutor`

---

## Roadmap

- [ ] MCP server layer for AI-powered deck analysis
  - `list_decks` — deck metadata for a user
  - `get_deck` — full enriched card list
  - `analyze_deck` — mana curve, category breakdown, salt, combos, win conditions
  - `find_card` — which decks contain a given card
  - `deck_value` — price breakdown by vendor
- [ ] Cross-deck card inventory and overlap detection
- [ ] Upgrade suggestion engine based on existing collection

---

## Notes

- Scryfall data is cached locally to `scryfall_cache.json` to minimize API calls and respect rate limits
- The pipeline uses resume tracking via `output/.progress.json` so long syncs survive interruptions
- The database is fully rebuildable from the JSON output files at any time
- `sqlite3` is part of the Python standard library — no separate install needed