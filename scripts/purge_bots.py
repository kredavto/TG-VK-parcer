"""Удалить из базы чаты с ботами, контакты-боты и всё, что из них собрано.

Боты — это служебные диалоги и аккаунты, а не целевая аудитория: контакты
из них засоряют выгрузку. Скрипт удаляет:

* источники-боты (meta.is_bot = 1) вместе с их элементами и связями;
* контакты, чьё имя пользователя оканчивается на «bot» — Telegram резервирует
  такие имена под ботов, поэтому это надёжный признак;
* контакты, которые после этого больше нигде не встречаются.

Пример:
    python scripts/purge_bots.py ./data/contacts.db
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
from pathlib import Path

#: Виды контактов, у которых проверяется имя пользователя.
BOT_CHECKED_KINDS = ("telegram", "telegram_id", "messenger", "vk")
#: Имя пользователя: только такие строки считаем именем.
USERNAME_RE = re.compile(r"^[a-z0-9_]{2,}$")


def _looks_like_bot(row: sqlite3.Row) -> bool:
    """Контакт-бот: имя пользователя оканчивается на «bot»."""
    kind = str(row["kind"] or "")
    if kind not in BOT_CHECKED_KINDS:
        return False
    name = str(row["tg_username"] or "").strip().lstrip("@").lower()
    if not name:
        name = str(row["normalized"] or "").strip().lstrip("@").lower()
    if not USERNAME_RE.match(name):
        return False
    return name.endswith("bot")


def main() -> int:
    if len(sys.argv) < 2:
        print("Укажите базу: python scripts/purge_bots.py data/tg.db")
        return 1

    db_path = Path(sys.argv[1])
    if not db_path.exists():
        print(f"База не найдена: {db_path}")
        return 1

    # Ключи источников, которые нужно удалить вручную (--key, можно повторять).
    extra_keys = [
        sys.argv[index + 1]
        for index, arg in enumerate(sys.argv)
        if arg == "--key" and index + 1 < len(sys.argv)
    ]

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row

    bot_uids: list[str] = []
    for row in conn.execute("SELECT uid, meta FROM sources"):
        meta = {}
        try:
            meta = json.loads(row["meta"] or "{}")
        except (TypeError, ValueError):
            meta = {}
        if meta.get("is_bot"):
            bot_uids.append(row["uid"])

    if extra_keys:
        placeholders = ",".join("?" for _ in extra_keys)
        for row in conn.execute(
            f"SELECT uid FROM sources WHERE key IN ({placeholders})", extra_keys
        ).fetchall():
            if row["uid"] not in bot_uids:
                bot_uids.append(row["uid"])
        print(f"Источников к удалению по ключу: {len(extra_keys)}")

    bot_contacts = [
        int(row["id"])
        for row in conn.execute(
            "SELECT id, kind, normalized, tg_username FROM contacts"
        )
        if _looks_like_bot(row)
    ]

    if not bot_uids and not bot_contacts:
        print("Ботов не найдено — нечего удалять.")
        conn.close()
        return 0

    items = links = 0
    if bot_uids:
        placeholders = ",".join("?" for _ in bot_uids)
        print(f"Источников-ботов: {len(bot_uids)}")
        items = conn.execute(
            f"SELECT COUNT(*) FROM items WHERE source_uid IN ({placeholders})", bot_uids
        ).fetchone()[0]
        links = conn.execute(
            f"SELECT COUNT(*) FROM contact_items WHERE item_id IN "
            f"(SELECT id FROM items WHERE source_uid IN ({placeholders}))",
            bot_uids,
        ).fetchone()[0]
        conn.execute(
            f"DELETE FROM contact_items WHERE item_id IN "
            f"(SELECT id FROM items WHERE source_uid IN ({placeholders}))",
            bot_uids,
        )
        conn.execute(
            f"DELETE FROM items WHERE source_uid IN ({placeholders})", bot_uids
        )
        conn.execute(
            f"DELETE FROM sources WHERE uid IN ({placeholders})", bot_uids
        )

    if bot_contacts:
        print(f"Контактов-ботов: {len(bot_contacts)}")
        placeholders = ",".join("?" for _ in bot_contacts)
        links += conn.execute(
            f"DELETE FROM contact_items WHERE contact_id IN ({placeholders})",
            bot_contacts,
        ).rowcount
        conn.execute(f"DELETE FROM contacts WHERE id IN ({placeholders})", bot_contacts)

    # Контакты без связей больше не существуют
    conn.execute("DELETE FROM contacts WHERE id NOT IN (SELECT contact_id FROM contact_items)")
    conn.commit()

    total_items = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
    total_contacts = conn.execute("SELECT COUNT(*) FROM contacts").fetchone()[0]
    total_links = conn.execute("SELECT COUNT(*) FROM contact_items").fetchone()[0]
    total_sources = conn.execute("SELECT COUNT(*) FROM sources").fetchone()[0]

    print(f"Удалено: элементов {items}, связей {links}")
    print(
        f"Осталось: источников {total_sources}, элементов {total_items}, "
        f"контактов {total_contacts}, связей {total_links}"
    )
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
