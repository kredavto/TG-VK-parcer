"""Сводный отчёт по базе контактов: объём, типы, источники, примеры.

Пример:
    python scripts/report.py ./data/contacts.db
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path


def main() -> int:
    if len(sys.argv) < 2:
        print("Укажите путь к базе: python scripts/report.py data/contacts.db")
        return 1

    db_path = Path(sys.argv[1])
    if not db_path.exists():
        print(f"База не найдена: {db_path}")
        return 1

    conn = sqlite3.connect(str(db_path))

    def scalar(sql: str) -> int:
        row = conn.execute(sql).fetchone()
        return int(row[0]) if row else 0

    print(f"База: {db_path}")
    print(f"  источников : {scalar('select count(*) from sources')}")
    print(f"  элементов  : {scalar('select count(*) from items')}")
    print(f"  контактов  : {scalar('select count(*) from contacts')}")
    print(f"  связей     : {scalar('select count(*) from contact_items')}")

    print("\nИсточники по платформам:")
    for platform, count in conn.execute(
        "select platform, count(*) from sources group by platform order by 2 desc"
    ):
        print(f"  {platform:10} {count}")

    print("\nКонтакты по типам:")
    for kind, count in conn.execute(
        "select kind, count(*) from contacts group by kind order by 2 desc"
    ):
        print(f"  {kind:10} {count}")

    print("\nТоп-10 чатов по числу найденных контактов:")
    for title, key, count in conn.execute(
        """
        SELECT s.title, s.key, count(ci.id)
          FROM contact_items ci
          JOIN items   i ON i.id = ci.item_id
          JOIN sources s ON s.uid = i.source_uid
         GROUP BY s.uid
         ORDER BY count(ci.id) DESC
         LIMIT 10
        """
    ):
        print(f"  {count:6}  {title or key}")

    print("\nЛучшие контакты (телефоны и почта) по достоверности:")
    for kind, value, display, score, hits in conn.execute(
        """
        SELECT kind, value, display, score, occurrences
          FROM contacts
         WHERE kind IN ('phone', 'email')
         ORDER BY score DESC, occurrences DESC
         LIMIT 12
        """
    ):
        print(f"  {kind:6} {value:34} score={score:.2f} вхождений={hits}  {display or ''}")

    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
