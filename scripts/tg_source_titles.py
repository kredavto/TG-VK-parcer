"""Проставить реальные названия Telegram-чатов уже собранным источникам.

При сборе ключ источника — это @username или числовой id, а в выгрузке нужно
человекочитаемое название («BYBIT Комьюнити», «БИЗНЕС-ЧАТ | РФ»). Скрипт
разрешает каждый источник через MTProto и обновляет title.

Пример:
    python scripts/tg_source_titles.py ./data/tg.db
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from contact_harvester.config import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")


def main() -> int:
    if len(sys.argv) < 2:
        print("Укажите базу: python scripts/tg_source_titles.py data/tg.db")
        return 1

    db_path = Path(sys.argv[1])
    if not db_path.exists():
        print(f"База не найдена: {db_path}")
        return 1

    from contact_harvester.sources.telegram import TelegramMTProtoSource

    source = TelegramMTProtoSource(
        api_id=int(os.environ.get("CH_TELEGRAM_API_ID", "0")),
        api_hash=os.environ.get("CH_TELEGRAM_API_HASH", ""),
        session_path=str(ROOT / "data" / "tg_user.session"),
    )

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT id, uid, key, title FROM sources WHERE platform = 'telegram' ORDER BY id"
    ).fetchall()

    async def _work() -> int:
        from telethon import types  # type: ignore import-not-found

        await source._ensure_connected()
        if not await source._client.is_user_authorized():
            print("Сессия не авторизована — выполните scripts/tg_qr_login.py")
            return 1

        updated = 0
        for row in rows:
            key = row["key"]
            try:
                entity = await source._resolve_entity(source._client, key)
            except Exception:  # noqa: BLE001 - чат мог быть недоступен
                continue

            title = source._entity_title(entity, key)
            if not title:
                continue

            if isinstance(entity, types.Channel):
                kind = "канал" if entity.broadcast else "группа"
            elif isinstance(entity, types.Chat):
                kind = "чат"
            elif isinstance(entity, types.User):
                kind = "бот" if entity.bot else "пользователь"
            else:
                kind = ""

            username = getattr(entity, "username", "") or ""
            meta = {
                "backend": "mtproto",
                "username": username,
                "chat_kind": kind,
                "is_bot": bool(kind == "бот"),
            }
            conn.execute(
                "UPDATE sources SET title = ?, meta = ? WHERE id = ?",
                (title, json.dumps(meta, ensure_ascii=False), row["id"]),
            )
            updated += 1
            flag = " [БОТ]" if meta["is_bot"] else ""
            print(f"  {row['uid']} -> {title}{flag}" + (f" (@{username})" if username else ""))

        conn.commit()
        return updated

    try:
        updated = source._run(_work())
        print(f"Обновлено названий: {updated}")
    finally:
        conn.close()
        source.close()

    return 0


if __name__ == "__main__":
    sys.exit(main())
