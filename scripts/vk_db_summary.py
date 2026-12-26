"""Сводка по базе VK: источники, записи, контакты, типы."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

DB = Path(sys.argv[1] if len(sys.argv) > 1 else "data/vk.db")
con = sqlite3.connect(DB)
cur = con.cursor()

print(f"база: {DB}")
print("источников:", cur.execute("SELECT COUNT(*) FROM sources").fetchone()[0])
print("записей:   ", cur.execute("SELECT COUNT(*) FROM items").fetchone()[0])
print("контактов: ", cur.execute("SELECT COUNT(*) FROM contacts").fetchone()[0])
print("привязок:  ", cur.execute("SELECT COUNT(*) FROM contact_items").fetchone()[0])

print("\nзаписи по kind:")
for row in cur.execute("SELECT kind, COUNT(*) FROM items GROUP BY kind ORDER BY 2 DESC"):
    print(f"  {row[0]:10s} {row[1]}")

print("\nконтакты по kind:")
for row in cur.execute("SELECT kind, COUNT(*) FROM contacts GROUP BY kind ORDER BY 2 DESC"):
    print(f"  {row[0]:10s} {row[1]}")

print("\nисточники (key | название | записей):")
for row in cur.execute(
    """
    SELECT s.key, s.title, COUNT(i.id)
    FROM sources s LEFT JOIN items i ON i.source_key = s.key AND i.platform = s.platform
    GROUP BY s.platform, s.key ORDER BY s.platform, s.key
    """
):
    print(f"  {row[0]:>12s} | {str(row[1])[:34]:34s} | {row[2]}")
con.close()
