"""Проверка, сколько элементов базы уже содержит ник и id автора.

Пример:
    python scripts/check_author_meta.py data/tg.db
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path


def main() -> int:
    if len(sys.argv) < 2:
        print("Укажите базу: python scripts/check_author_meta.py data/tg.db")
        return 1
    db_path = Path(sys.argv[1])
    if not db_path.exists():
        print(f"База не найдена: {db_path}")
        return 1

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    total = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
    with_username = 0
    with_company = 0
    with_website = 0
    for row in conn.execute("SELECT meta FROM items"):
        try:
            meta = json.loads(row["meta"] or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(meta, dict):
            continue
        if meta.get("author_username"):
            with_username += 1
        if meta.get("company"):
            with_company += 1
        if meta.get("website"):
            with_website += 1
    print(
        f"{db_path.name}: элементов {total}, с ником автора {with_username}, "
        f"с компанией {with_company}, с сайтом {with_website}"
    )
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
