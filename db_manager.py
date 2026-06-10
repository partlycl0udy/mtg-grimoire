# db_manager.py - Keep this in your project to help Claude understand your workflow
import sqlite3
import json

def run_query(query, params=()):
    with sqlite3.connect("mtg.db") as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(query, params).fetchall()

# Example: Get Deck Stats
def get_deck_stats(deck_name):
    query = """
    SELECT c.name, dc.quantity, c.cmc, c.prices
    FROM deck_cards dc
    JOIN decks d ON dc.deck_id = d.id
    JOIN cards c ON dc.scryfall_id = c.scryfall_id
    WHERE d.name = ?
    """
    return run_query(query, (deck_name,))


