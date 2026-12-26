"""Живой сбор контактов по всем чатам папки Telegram через MTProto.

Берёт состав папки (messages.getDialogFilters), читает историю каждого чата
Telethon-ом (это работает для групп, где публичное превью t.me/s пустое) и
складывает найденные контакты в ту же БД, что и остальные источники.

Примеры:
    python scripts/tg_collect_folder.py --folder "Лиды" --db ./data/tg.db -l 200
    python scripts/tg_collect_folder.py --folder "Лиды" --list-only

Требуется авторизованная сессия data/tg_user.session (scripts/tg_qr_login.py).
Секреты не печатаются.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from contact_harvester.config import load_dotenv, load_config  # noqa: E402

load_dotenv(ROOT / ".env")


def main() -> int:
    from contact_harvester.pipeline import Collector, load_suppressions
    from contact_harvester.sources.telegram import TelegramMTProtoSource
    from contact_harvester.storage import Storage

    parser = argparse.ArgumentParser(description="Сбор контактов по папке Telegram")
    parser.add_argument("--folder", default="Лиды", help="имя папки (по умолчанию «Лиды»)")
    parser.add_argument("--db", default="", help="путь к БД (по умолчанию из конфига)")
    parser.add_argument("-l", "--limit", type=int, default=200, help="сообщений на чат")
    parser.add_argument("--min-score", type=float, default=0.0)
    parser.add_argument("--list-only", action="store_true", help="только показать состав")
    args = parser.parse_args()

    cfg = load_config()
    db_path = Path(args.db or cfg.db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)

    source = TelegramMTProtoSource(
        api_id=int(os.environ.get("CH_TELEGRAM_API_ID", "0")),
        api_hash=os.environ.get("CH_TELEGRAM_API_HASH", ""),
        phone=os.environ.get("CH_TELEGRAM_PHONE"),
        session_path=str(ROOT / "data" / "tg_user.session"),
        bot_username=cfg.telegram_bot_username,
    )

    try:
        account = source.account()
        print(f"Аккаунт: {account.get('first_name', '')} {account.get('last_name', '')} "
              f"(id {account.get('id')})")

        try:
            rows = source.folder_chats(args.folder)
        except RuntimeError as exc:
            print(str(exc))
            return 2

        print(f"\nПапка «{args.folder}»: {len(rows)} чатов\n")
        for row in rows:
            print(
                f"  - {row['title']} | @{row['username'] or '-'} | {row['kind']} | "
                f"id={row['id']} | вы админ: {'да' if row['is_admin'] else 'нет'}"
            )

        if args.list_only:
            return 0

        targets = [row["target"] for row in rows if row["target"]]
        if not targets:
            print("\nНе удалось определить ни одного чата для чтения.")
            return 2

        storage = Storage(str(db_path))
        collector = Collector(
            storage,
            default_region=cfg.default_region,
            suppressions=load_suppressions(cfg.suppress_file),
            min_score=args.min_score,
            phone_prefixes=cfg.phone_prefixes,
            on_progress=lambda msg: print(msg, flush=True),
        )

        print(f"\nСобираю {len(targets)} чатов, лимит {args.limit} сообщений на чат\n")
        try:
            stats = collector.collect_many(source, targets, limit=args.limit)
            storage.commit()
            print("\nИтог:")
            print(f"  элементов просмотрено : {stats.items_seen}")
            print(f"  новых элементов        : {stats.items_new}")
            print(f"  контактов найдено     : {stats.contacts_found}")
            print(f"  привязок сохранено    : {stats.hits}")
            if stats.errors:
                print(f"  ошибок                : {len(stats.errors)}")
                for error in stats.errors[:10]:
                    print(f"    - {error}")
        finally:
            storage.close()
    finally:
        source.close()

    return 0


if __name__ == "__main__":
    sys.exit(main())
