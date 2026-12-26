"""Печать списка источников из базы: платформа, ключ, название, число контактов.

Пример:
    python scripts/list_sources.py data/tg.db
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path


def main() -> int:
    if len(sys.argv) < 2:
        print("Укажите базу: python scripts/list_sources.py data/tg.db")
        return 1
    db_path = Path(sys.argv[1])
    if not db_path.exists():
        print(f"База не найдена: {db_path}")
        return 1

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT s.platform, s.key, s.title, s.url, COUNT(DISTINCT c.id) AS contacts "
        "FROM sources s "
        "LEFT JOIN items i ON i.source_uid = s.uid "
        "LEFT JOIN contact_items ci ON ci.item_id = i.id "
        "LEFT JOIN contacts c ON c.id = ci.contact_id "
        "GROUP BY s.uid ORDER BY s.platform, contacts DESC"
    ).fetchall()

    for row in rows:
        print(
            f"{row['platform']}\t{row['key']}\t{row['title']}\t{row['url']}\t{row['contacts']}"
        )
    print(f"Всего источников: {len(rows)}")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
