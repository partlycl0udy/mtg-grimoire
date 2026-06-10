import requests, json
from archidekt_client import get_deck,extract_cards_from_deck
from scryfall_client import enrich_card_list
from pathlib import Path

HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; ArchidektDeckAgent/1.0)",
    "Accept": "application/json",
    "Referer": "https://archidekt.com/",
}

# Test the ownerUsername param instead of owner+ownerexact
params = {
    "ownerUsername": "PartlierCloudier",
    "pageSize": 100,
    "page": 1,
    "orderBy": "-createdAt",
}

r = requests.get("https://archidekt.com/api/decks/21281795/", headers=HEADERS)
data = r.json()

# Show structure of first 2 cards
#for card in data.get("cards", [])[:2]:
 #   print(json.dumps(card, indent=2))
  #  print("---")
    
r2 = requests.get("https://archidekt.com/api/decks/v3/", headers=HEADERS, params=params)
data2 = r2.json()
first = data2["results"][0]
print(json.dumps({k: v for k, v in first.items()}, indent=2))
#print(json.dumps({k: v for k, v in data.items() if k != "cards"}, indent=2))
#print(list(data.keys()))

DECK_ID = 21281795
raw = get_deck(DECK_ID)
cards = extract_cards_from_deck(raw)

print(f'Raw cards: {len(cards)}')

enriched = enrich_card_list(cards)
print(f'Enriched cards: {len(enriched)}')

print("\n=== Scryfall ID Check ===")

missing = 0
present = 0

for c in enriched[:20]: # sample first 20 cards
    s = c.get("scryfall_id") or {}
    sid = s.get("id")

    print({
        "name": c.get("name"),
        "edition": c.get("edition_code"),
        "collector_number": c.get("collector_number"),
        "scryfall_id": sid,
        "scryfall_keys": list(s.keys()) if s else None,
    })

    if sid:
        present += 1   
    else:        
        missing += 1

print(f"\nPresent: {present}, Missing: {missing}")

for f in Path("output").glob("*.json"):
    if f.name.startswith(".") or f.name == "progress.json":
        continue
    deck = json.loads(f.read_text(encoding="utf-8"))
    cards = deck.get("cards", [])
    total = sum(c.get("quantity", 1) for c in cards)  # ← expand by quantity
    print(f"{f.name}: {total} cards")
