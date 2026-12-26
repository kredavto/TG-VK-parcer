"""Показать контекст найденных контактов по значению (диагностика).

Пример:
    python scripts/inspect_contact.py ./data/contacts.db 1839638859
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path


def main() -> int:
    if len(sys.argv) < 3:
        print("Использование: python scripts/inspect_contact.py <база> <значение>")
        return 1

    conn = sqlite3.connect(str(Path(sys.argv[1])))
    value = sys.argv[2].strip()

    rows = list(
        conn.execute(
            """
            SELECT c.kind, c.value, c.score, c.occurrences,
                   s.title, s.key, i.url, i.author, substr(i.text, 1, 4000)
              FROM contacts c
              JOIN contact_items ci ON ci.contact_id = c.id
              JOIN items   i ON i.id = ci.item_id
              JOIN sources s ON s.uid = i.source_uid
             WHERE c.value = ? OR c.normalized = ?
             LIMIT 12
            """,
            (value, value),
        )
    )
    if not rows:
        print("Ничего не найдено")
        return 1

    for kind, cvalue, score, occ, title, key, url, author, text in rows:
        print(f"[{kind}] {cvalue} score={score:.2f} вхождений={occ}")
        print(f"  чат   : {title or key}")
        print(f"  автор : {author}")
        print(f"  ссылка: {url}")
        digits = "".join(ch for ch in cvalue if ch.isdigit())
        position = text.find(digits) if digits else -1
        if position >= 0:
            window = text[max(0, position - 90): position + len(digits) + 90]
            print(f"  фрагмент: ...{window}...")
        else:
            print(f"  текст : {text[:400]!r}")
        print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
