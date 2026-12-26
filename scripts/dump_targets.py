"""Выгрузка списка целей из базы — чтобы пересобрать те же источники заново.

Берёт ключи и адреса источников из базы и пишет список целей для CLI:
Telegram — @username или числовой id чата, VK — screen_name или ссылка.

Пример:
    python scripts/dump_targets.py data/tg.db data/tg_targets.txt
    python scripts/dump_targets.py data/vk.db data/vk_targets.txt
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path


def main() -> int:
    if len(sys.argv) < 3:
        print("Укажите базу и файл: python scripts/dump_targets.py data/tg.db data/tg_targets.txt")
        return 1

    db_path = Path(sys.argv[1])
    out_path = Path(sys.argv[2])
    if not db_path.exists():
        print(f"База не найдена: {db_path}")
        return 1

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT platform, key, url FROM sources ORDER BY platform, key").fetchall()
    conn.close()

    lines = ["# Список целей, собранный из базы. Строки с # игнорируются.", ""]
    seen: set[str] = set()
    for row in rows:
        key = str(row["key"] or "").strip()
        url = str(row["url"] or "").strip()
        platform = str(row["platform"] or "")
        if platform == "telegram":
            target = key if key else url
        else:
            target = url or key
        if not target or target in seen:
            continue
        seen.add(target)
        lines.append(target)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Целей записано: {len(seen)} -> {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
