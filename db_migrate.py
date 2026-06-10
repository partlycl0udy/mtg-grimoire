"""
db_migrate.py
Initializes the SQLite database schema and imports all existing
JSON output files from ./output/ into the database.

Safe to re-run — uses INSERT OR REPLACE so existing rows are updated,
not duplicated.

Usage:
    python db_migrate.py                  # import from ./output/
    python db_migrate.py --db custom.db   # use a different DB file
    python db_migrate.py --wipe           # drop and recreate all tables first
"""

import json
import sqlite3
import argparse
from pathlib import Path
from datetime import datetime, timezone

OUTPUT_DIR = Path(__file__).parent / "output"
DEFAULT_DB  = Path(__file__).parent / "mtg.db"


# ── Schema ────────────────────────────────────────────────────────────────────

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    username        TEXT    NOT NULL UNIQUE COLLATE NOCASE,
    last_synced_at  TEXT
);

CREATE TABLE IF NOT EXISTS decks (
    id                    INTEGER PRIMARY KEY,   -- Archidekt deck ID
    user_id               INTEGER NOT NULL REFERENCES users(id),
    name                  TEXT    NOT NULL,
    format                TEXT,
    description           TEXT,
    source_url            TEXT,
    archidekt_updated_at  TEXT,                  -- updatedAt from Archidekt API
    last_fetched_at       TEXT                   -- when we last pulled it
);

CREATE TABLE IF NOT EXISTS cards (
    scryfall_id      TEXT PRIMARY KEY,           -- Scryfall UUID — unique per printing
    oracle_id        TEXT,                       -- Scryfall oracle UUID — same across printings
    name             TEXT NOT NULL,
    edition_code     TEXT,
    collector_number TEXT,
    type_line        TEXT,
    mana_cost        TEXT,
    cmc              REAL,
    oracle_text      TEXT,
    flavor_text      TEXT,
    colors           TEXT,                       -- JSON array e.g. '["G","U"]'
    color_identity   TEXT,                       -- JSON array
    keywords         TEXT,                       -- JSON array
    rarity           TEXT,
    image_normal     TEXT,
    image_art_crop   TEXT,
    image_status     TEXT,
    scryfall_uri     TEXT,
    rulings_uri      TEXT,
    legalities       TEXT,                       -- JSON object
    prices           TEXT,                       -- JSON object
    edhrec_rank      INTEGER,                    -- EDHREC rank from Archidekt
    salt             REAL,                       -- salt score from Archidekt
    combo_ids        TEXT,                       -- JSON array of atomicCombo IDs
    potential_combos TEXT,                       -- JSON array of potentialCombo IDs
    two_card_combos  TEXT,                       -- JSON array of twoCardCombo IDs
    mana_production  TEXT,                       -- JSON object e.g. {"U":1,"R":1}
    is_game_changer  INTEGER,                    -- boolean 0/1
    is_extra_turns   INTEGER,                    -- boolean 0/1
    is_tutor         INTEGER,                    -- boolean 0/1
    cached_at        TEXT
);

CREATE TABLE IF NOT EXISTS deck_cards (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    deck_id           INTEGER NOT NULL REFERENCES decks(id) ON DELETE CASCADE,
    scryfall_id       TEXT REFERENCES cards(scryfall_id),
    quantity          INTEGER NOT NULL DEFAULT 1,
    category          TEXT,
    edition_code      TEXT,
    collector_number  TEXT,
    card_key          TEXT NOT NULL,

    UNIQUE(deck_id, card_key)
);

CREATE TABLE IF NOT EXISTS rulings (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    oracle_id        TEXT NOT NULL,
    source           TEXT, --"wotc" or "scryfall"
    published_at     TEXT,
    comment          TEXT,

    UNIQUE(oracle_id, source, published_at)
);

CREATE INDEX IF NOT EXISTS idx_deck_cards_deck    ON deck_cards(deck_id);
CREATE INDEX IF NOT EXISTS idx_deck_cards_card    ON deck_cards(scryfall_id);
CREATE INDEX IF NOT EXISTS idx_cards_name         ON cards(name);
CREATE INDEX IF NOT EXISTS idx_cards_oracle_id    ON cards(oracle_id);
CREATE INDEX IF NOT EXISTS idx_decks_user         ON decks(user_id);
CREATE INDEX IF NOT EXISTS idx_rulings_oracle_id  ON rulings(oracle_id);
CREATE INDEX IF NOT EXISTS idx_cards_salt         ON cards(salt);
CREATE INDEX IF NOT EXISTS idx_cards_edhrec_rank  ON cards(edhrec_rank);
"""


# ── Helpers ───────────────────────────────────────────────────────────────────

def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def json_col(value) -> str | None:
    """Serialize a list or dict to a JSON string for storage, or None."""
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False)


def connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init_schema(conn: sqlite3.Connection, wipe: bool = False):
    if wipe:
        print("  [DB] Wiping existing tables...")
        for table in ("rulings", "deck_cards", "decks", "cards", "users"):
            conn.execute(f"DROP TABLE IF EXISTS {table}")
        conn.commit()
    conn.executescript(SCHEMA)
    conn.commit()
    print("  [DB] Schema ready")


# ── Source mapping ────────────────────────────────────────────────────────────

def build_card_record(card: dict) -> dict | None:
    """
    Merge data from card.scryfall (trimmed) and card.archidekt.card / oracleCard
    into a single flat dict suitable for upsert_card.

    Priority:
      - scryfall_id, oracle_id, image_uris, image_status, scryfall_uri,
        rulings_uri                          → card.scryfall
      - type_line, mana_cost, cmc, oracle_text, colors, color_identity,
        keywords, legalities                 → card.archidekt.card.oracleCard
      - prices, rarity, collector_number,
        edition_code                         → card.archidekt.card
      - edhrec_rank, salt, combo_ids,
        potential_combos, two_card_combos,
        mana_production, is_game_changer,
        is_extra_turns, is_tutor             → card.archidekt.card.oracleCard
      - name                                 → scryfall first, fall back to
                                               oracleCard or top-level card name
    """
    scryfall      = card.get("scryfall") or {}
    archidekt     = card.get("archidekt") or {}
    arch_card     = archidekt.get("card") or {}
    oracle        = arch_card.get("oracleCard") or {}
    edition       = arch_card.get("edition") or {}
    image_uris    = scryfall.get("image_uris") or {}

    scryfall_id = scryfall.get("id")
    if not scryfall_id:
        return None  # nothing to anchor this card to

    # Colors from Scryfall use single letters ("G"), Archidekt uses full words
    # ("Green"). Prefer Scryfall since it matches the DB convention.
    colors         = scryfall.get("colors")         or _arch_colors(oracle.get("colors"))
    color_identity = scryfall.get("color_identity") or _arch_colors(oracle.get("colorIdentity"))

    return {
        "scryfall_id":      scryfall_id,
        "oracle_id":        scryfall.get("oracle_id") or oracle.get("uid"),
        "name":             scryfall.get("name")      or oracle.get("name") or card.get("name"),
        "edition_code":     edition.get("editioncode"),
        "collector_number": arch_card.get("collectorNumber"),
        "type_line":        scryfall.get("type_line") or _build_type_line(oracle),          # not in trimmed scryfall, but
        "mana_cost":        scryfall.get("mana_cost")           # may be present if trim was skipped;
                            or oracle.get("manaCost"),          # fall back to archidekt either way
        "cmc":              scryfall.get("cmc")
                            or oracle.get("cmc"),
        "oracle_text":      scryfall.get("oracle_text")
                            or oracle.get("text"),
        "flavor_text":      arch_card.get("flavor")
                            or scryfall.get("flavor_text"),
        "colors":           colors,
        "color_identity":   color_identity,
        "keywords":         scryfall.get("keywords")
                            or oracle.get("keywords"),
        "rarity":           scryfall.get("rarity")
                            or arch_card.get("rarity"),
        "image_normal":     image_uris.get("normal"),
        "image_art_crop":   image_uris.get("art_crop"),
        "image_status":     scryfall.get("image_status"),
        "scryfall_uri":     scryfall.get("scryfall_uri"),
        "rulings_uri":      scryfall.get("rulings_uri"),
        "legalities":       scryfall.get("legalities")
                            or oracle.get("legalities"),
        "prices":           scryfall.get("prices")
                            or arch_card.get("prices"),
        "edhrec_rank":      oracle.get("edhrecRank"),
        "salt":             oracle.get("salt"),
        "combo_ids":        oracle.get("atomicCombos"),
        "potential_combos": oracle.get("potentialCombos"),
        "two_card_combos":  oracle.get("twoCardComboIds"),
        "mana_production":  oracle.get("manaProduction"),
        "is_game_changer":  int(oracle.get("gameChanger") or False),
        "is_extra_turns":   int(oracle.get("extraTurns") or False),
        "is_tutor":         int(oracle.get("tutor") or False),
    }


def _arch_colors(color_list: list | None) -> list | None:
    """
    Convert Archidekt full-word colors to Scryfall single-letter format.
    e.g. ["Green", "Blue"] → ["G", "U"]
    Returns None if input is None or empty.
    """
    if not color_list:
        return None
    mapping = {
        "White": "W", "Blue": "U", "Black": "B",
        "Red": "R", "Green": "G", "Colorless": "C",
    }
    return [mapping.get(c, c) for c in color_list]

def _build_type_line(oracle: dict) -> str | None:
    """Reconstruct type line from Archidekt's split type arrays."""
    super_types = oracle.get("superTypes") or []
    types       = oracle.get("types") or []
    sub_types   = oracle.get("subTypes") or []

    left = " ".join(super_types + types).strip()
    if not left:
        return None

    return f"{left} - {' '.join(sub_types)}" if sub_types else left

# ── Upsert helpers ────────────────────────────────────────────────────────────

def upsert_user(conn: sqlite3.Connection, username: str) -> int:
    conn.execute("""
        INSERT INTO users (username, last_synced_at)
        VALUES (?, ?)
        ON CONFLICT(username) DO UPDATE SET last_synced_at = excluded.last_synced_at
    """, (username, now_iso()))
    conn.commit()
    row = conn.execute("SELECT id FROM users WHERE username = ? COLLATE NOCASE", (username,)).fetchone()
    return row["id"]


def upsert_deck(conn: sqlite3.Connection, user_id: int, deck: dict) -> int:
    conn.execute("""
        INSERT INTO decks (id, user_id, name, format, description, source_url, archidekt_updated_at, last_fetched_at)
        VALUES (:id, :user_id, :name, :format, :description, :source_url, :archidekt_updated_at, :last_fetched_at)
        ON CONFLICT(id) DO UPDATE SET
            name                 = excluded.name,
            format               = excluded.format,
            description          = excluded.description,
            source_url           = excluded.source_url,
            archidekt_updated_at = excluded.archidekt_updated_at,
            last_fetched_at      = excluded.last_fetched_at
    """, {
        "id":                   deck["deck_id"],
        "user_id":              user_id,
        "name":                 deck["deck_name"],
        "format":               deck.get("format"),
        "description":          deck.get("description"),
        "source_url":           deck.get("source_url"),
        "archidekt_updated_at": deck.get("archidekt_updated_at"),
        "last_fetched_at":      now_iso(),
    })
    conn.commit()
    return deck["deck_id"]


def upsert_card(conn: sqlite3.Connection, record: dict):
    """Insert or update a card row from a merged record dict."""
    conn.execute("""
        INSERT INTO cards (
            scryfall_id, oracle_id, name, edition_code, collector_number,
            type_line, mana_cost, cmc, oracle_text, flavor_text,
            colors, color_identity, keywords, rarity,
            image_normal, image_art_crop, image_status,
            scryfall_uri, rulings_uri,
            legalities, prices,
            edhrec_rank, salt,
            combo_ids, potential_combos, two_card_combos,
            mana_production,
            is_game_changer, is_extra_turns, is_tutor,
            cached_at
        ) VALUES (
            :scryfall_id, :oracle_id, :name, :edition_code, :collector_number,
            :type_line, :mana_cost, :cmc, :oracle_text, :flavor_text,
            :colors, :color_identity, :keywords, :rarity,
            :image_normal, :image_art_crop, :image_status,
            :scryfall_uri, :rulings_uri,
            :legalities, :prices,
            :edhrec_rank, :salt,
            :combo_ids, :potential_combos, :two_card_combos,
            :mana_production,
            :is_game_changer, :is_extra_turns, :is_tutor,
            :cached_at
        )
        ON CONFLICT(scryfall_id) DO UPDATE SET
            oracle_id        = excluded.oracle_id,
            name             = excluded.name,
            edition_code     = excluded.edition_code,
            collector_number = excluded.collector_number,
            type_line        = excluded.type_line,
            mana_cost        = excluded.mana_cost,
            cmc              = excluded.cmc,
            oracle_text      = excluded.oracle_text,
            flavor_text      = excluded.flavor_text,
            colors           = excluded.colors,
            color_identity   = excluded.color_identity,
            keywords         = excluded.keywords,
            rarity           = excluded.rarity,
            image_normal     = excluded.image_normal,
            image_art_crop   = excluded.image_art_crop,
            image_status     = excluded.image_status,
            scryfall_uri     = excluded.scryfall_uri,
            rulings_uri      = excluded.rulings_uri,
            legalities       = excluded.legalities,
            prices           = excluded.prices,
            edhrec_rank      = excluded.edhrec_rank,
            salt             = excluded.salt,
            combo_ids        = excluded.combo_ids,
            potential_combos = excluded.potential_combos,
            two_card_combos  = excluded.two_card_combos,
            mana_production  = excluded.mana_production,
            is_game_changer  = excluded.is_game_changer,
            is_extra_turns   = excluded.is_extra_turns,
            is_tutor         = excluded.is_tutor,
            cached_at        = excluded.cached_at
    """, {
        **record,
        "colors":           json_col(record.get("colors")),
        "color_identity":   json_col(record.get("color_identity")),
        "keywords":         json_col(record.get("keywords")),
        "legalities":       json_col(record.get("legalities")),
        "prices":           json_col(record.get("prices")),
        "combo_ids":        json_col(record.get("combo_ids")),
        "potential_combos": json_col(record.get("potential_combos")),
        "two_card_combos":  json_col(record.get("two_card_combos")),
        "mana_production":  json_col(record.get("mana_production")),
        "cached_at":        now_iso(),
    })


def upsert_deck_card(conn: sqlite3.Connection, deck_id: int, card: dict):
    scryfall_id      = (card.get("scryfall") or {}).get("id")
    arch_card        = (card.get("archidekt") or {}).get("card") or {}
    edition_code     = (arch_card.get("edition") or {}).get("editioncode") or ""
    collector_number = arch_card.get("collectorNumber") or ""
    category         = card.get("category") or ""

    if scryfall_id:
        card_key = f"sf:{scryfall_id}:{category}:{collector_number}"
    else:
        card_key = f"ed:{edition_code}:{collector_number}:{category}"

    conn.execute("""
        INSERT INTO deck_cards (
            deck_id, scryfall_id, quantity, category,
            edition_code, collector_number, card_key
        )
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(deck_id, card_key) DO UPDATE SET
            quantity         = excluded.quantity,
            category         = excluded.category,
            edition_code     = excluded.edition_code,
            collector_number = excluded.collector_number
    """, (
        deck_id,
        scryfall_id,
        card.get("quantity", 1),
        category,
        edition_code,
        collector_number,
        card_key,
    ))


# ── Main import ───────────────────────────────────────────────────────────────

def import_json_files(conn: sqlite3.Connection, output_dir: Path):
    json_files = sorted(f for f in output_dir.glob("*.json") if not f.name.startswith("."))
    if not json_files:
        print(f"  No JSON files found in {output_dir}")
        return

    print(f"  Found {len(json_files)} deck file(s) to import")

    total_decks   = 0
    total_cards   = 0
    total_skipped = 0
    total_nulls   = 0

    for filepath in json_files:
        try:
            deck = json.loads(filepath.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"  [SKIP] {filepath.name}: could not read — {e}")
            total_skipped += 1
            continue

        # deck_id may be missing from older JSON files — fall back to filename
        if "deck_id" not in deck:
            try:
                deck["deck_id"] = int(filepath.stem.split("_")[0])
            except (ValueError, IndexError):
                print(f"  [SKIP] {filepath.name}: no deck_id and could not parse from filename")
                total_skipped += 1
                continue

        # deck_name may also be missing from older files
        if "deck_name" not in deck:
            deck["deck_name"] = deck.get("name", filepath.stem)

        owner   = deck.get("owner", "unknown")
        user_id = upsert_user(conn, owner)
        deck_id = upsert_deck(conn, user_id, deck)

        cards          = deck.get("cards", [])
        cards_imported = 0
        null_scryfall  = 0

        for card in cards:
            record = build_card_record(card)

            if record:
                upsert_card(conn, record)
            else:
                null_scryfall += 1

            upsert_deck_card(conn, deck_id, card)
            cards_imported += 1

        conn.commit()

        null_note = f"  ⚠️  {null_scryfall} cards had no scryfall_id" if null_scryfall else ""
        print(f"  [{deck_id}] '{deck['deck_name']}' — {cards_imported} cards{null_note and ', ' + null_note.strip()}")

        total_decks  += 1
        total_cards  += cards_imported
        total_nulls  += null_scryfall

    print(f"\n  Done: {total_decks} decks, {total_cards} card entries, {total_skipped} skipped")
    if total_nulls:
        print(f"  ⚠️  {total_nulls} cards across all decks had no scryfall_id and were not written to cards table")


# ── Entry point ───────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Migrate JSON deck output files into SQLite.")
    parser.add_argument("--db",     default=str(DEFAULT_DB),   help="Path to SQLite database file")
    parser.add_argument("--wipe",   action="store_true",        help="Drop and recreate all tables before importing")
    parser.add_argument("--output", default=str(OUTPUT_DIR),   help="Path to JSON output directory")
    args = parser.parse_args()

    db_path     = Path(args.db)
    output_path = Path(args.output)

    print(f"\nDatabase : {db_path.resolve()}")
    print(f"JSON dir : {output_path.resolve()}")

    conn = connect(db_path)
    print(f"[DB] Connecting to: {DEFAULT_DB.resolve()}")
    init_schema(conn, wipe=args.wipe)
    import_json_files(conn, output_path)
    conn.close()

    print(f"\nAll done. Database at: {db_path.resolve()}")


if __name__ == "__main__":
    main()