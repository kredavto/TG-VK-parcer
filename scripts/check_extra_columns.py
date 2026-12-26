"""Проверка новых колонок карточки контакта: Telegram-ник, id, компания, сайт.

Показывает, сколько контактов заполнено и несколько примеров.

Пример:
    python scripts/check_extra_columns.py data/contacts.csv
    python scripts/check_extra_columns.py data/contacts.db
"""

from __future__ import annotations

import csv
import sqlite3
import sys
from pathlib import Path

FIELDS = ("tg_username", "tg_user_id", "company", "website")


def _from_csv(path: Path) -> tuple[list[dict[str, str]], list[str]]:
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        header = reader.fieldnames or []
        rows = list(reader)
    return rows, header


def _from_db(path: Path) -> tuple[list[dict[str, str]], list[str]]:
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    columns = [row["name"] for row in conn.execute("PRAGMA table_info(contacts)")]
    rows = [dict(row) for row in conn.execute("SELECT * FROM contacts")]
    conn.close()
    return rows, columns


def main() -> int:
    if len(sys.argv) < 2:
        print("Укажите файл: python scripts/check_extra_columns.py data/contacts.csv")
        return 1
    path = Path(sys.argv[1])
    if not path.exists():
        print(f"Файл не найден: {path}")
        return 1

    if path.suffix.lower() == ".csv":
        rows, header = _from_csv(path)
    else:
        rows, header = _from_db(path)

    print(f"{path.name}: строк {len(rows)}")
    missing = [field for field in FIELDS if field not in header]
    if missing:
        print(f"  !! нет колонок: {', '.join(missing)}")
    for field in FIELDS:
        if field in missing:
            continue
        filled = sum(1 for row in rows if str(row.get(field) or "").strip())
        print(f"  {field:14} заполнено {filled} из {len(rows)}")

    print("Примеры:")
    shown = 0
    for row in rows:
        if not any(str(row.get(field) or "").strip() for field in FIELDS):
            continue
        print(
            f"  {row.get('kind',''):9} {row.get('normalized','')[:28]:30}"
            f" {row.get('tg_username',''):16} {row.get('tg_user_id',''):12}"
            f" {row.get('company','')[:24]:26} {row.get('website','')[:34]}"
        )
        shown += 1
        if shown >= 8:
            break
    return 0


if __name__ == "__main__":
    sys.exit(main())
