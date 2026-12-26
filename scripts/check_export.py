"""Проверка CSV-выгрузки: телефоны вне префикса +7 9 и общие итоги."""

from __future__ import annotations

import csv
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
paths = sys.argv[1:] or ["data/contacts.csv"]

for raw_path in paths:
    path = ROOT / raw_path if not Path(raw_path).is_absolute() else Path(raw_path)
    with path.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    phones = [r for r in rows if r["kind"] == "phone"]
    bad = [r for r in phones if not r["normalized"].startswith("+79")]
    kinds = {}
    for row in rows:
        kinds[row["kind"]] = kinds.get(row["kind"], 0) + 1
    with_sources = sum(1 for r in rows if r.get("source_titles"))
    print(f"{path.name}: строк {len(rows)}, телефонов {len(phones)}, вне +79 — {len(bad)}")
    print(f"  по типам: {', '.join(f'{k}={v}' for k, v in sorted(kinds.items()))}")
    print(f"  строк с названием источника: {with_sources} из {len(rows)}")
    for row in bad[:10]:
        print("   !!", row["normalized"], "|", row["display"])
