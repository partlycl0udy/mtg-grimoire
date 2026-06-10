import json
from pathlib import Path

deck = json.loads(Path("output/19329084_Tifa_LockHURT.json").read_text(encoding="utf-8"))
cards = deck["cards"]
print(f"Total entries: {len(cards)}")
print(f"Total quantity: {sum(c['quantity'] for c in cards)}")

from collections import Counter
keys = []
for c in cards:
    sf_id = (c.get("scryfall") or {}).get("id")
    category = c.get("category") or ""
    key = f"sf:{sf_id}:{category}" if sf_id else f"ed:{c.get('edition_code')}:{c.get('collector_number')}:{category}"
    keys.append(key)

dupes = [(k, v) for k, v in Counter(keys).items() if v > 1]
print(f"Duplicate keys: {dupes}")