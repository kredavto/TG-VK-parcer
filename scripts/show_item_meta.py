"""Показать метаданные нескольких элементов базы — для отладки сбора.

Пример:
    python scripts/show_item_meta.py data/tg.db telegram:durov 5
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path


def main() -> int:
    if len(sys.argv) < 2:
        print("Укажите базу: python scripts/show_item_meta.py data/tg.db [источник] [сколько]")
        return 1
    db_path = Path(sys.argv[1])
    source = sys.argv[2] if len(sys.argv) > 2 else ""
    limit = int(sys.argv[3]) if len(sys.argv) > 3 else 5

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    query = "SELECT id, source_uid, author, author_id, meta FROM items"
    params: list[str] = []
    if source:
        query += " WHERE source_uid LIKE ?"
        params.append(f"%{source}%")
    query += " LIMIT ?"
    params.append(str(limit))
    for row in conn.execute(query, params):
        print(f"id={row['id']} src={row['source_uid']}")
        print(f"  author={row['author']!r} author_id={row['author_id']!r}")
        print(f"  meta={row['meta'][:300]}")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
