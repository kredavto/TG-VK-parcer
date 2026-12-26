"""Работа с папками Telegram через MTProto: список чатов и назначение бота.

Примеры:
    python scripts/tg_folder_admin.py --list --folder "Лиды"
    python scripts/tg_folder_admin.py --add-bot --folder "Лиды"

Сессия берётся из data/tg_user.session (её создаёт scripts/tg_login.py).
Секреты не печатаются.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from contact_harvester.config import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

SESSION = str(ROOT / "data" / "tg_user.session")
BOT_USERNAME = os.environ.get("CH_TELEGRAM_BOT_USERNAME", "@kontakty_VK_bot")


def admin_rights() -> "object":
    """Минимальные права: бот получает сообщения, но ничего не может менять."""
    from telethon.tl import types

    return types.ChatAdminRights(
        change_info=False,
        post_messages=False,
        edit_messages=False,
        delete_messages=False,
        ban_users=False,
        invite_users=False,
        pin_messages=False,
        add_admins=False,
        anonymous=False,
        manage_call=False,
        other=False,
        manage_topics=False,
        post_stories=False,
        edit_stories=False,
        delete_stories=False,
        manage_direct_messages=False,
        manage_ranks=False,
        manage_linked_peers=False,
        manage_welcome_messages=False,
    )


def filter_title(filt: object) -> str:
    """Заголовок папки: в Telethon 1.46 это TextWithEntities, а не строка."""
    title = getattr(filt, "title", "")
    text = getattr(title, "text", None)
    if isinstance(text, str):
        return text
    return str(title or "")


def chatlist_filters(filters: object) -> list:
    """Только фильтры-чатлисты: у них есть include_peers и числовой id."""
    return [f for f in getattr(filters, "filters", []) if hasattr(f, "include_peers")]


async def main_async(args: argparse.Namespace) -> int:
    from telethon import TelegramClient, functions, types

    client = TelegramClient(
        SESSION,
        int(os.environ.get("CH_TELEGRAM_API_ID", "0")),
        os.environ.get("CH_TELEGRAM_API_HASH", ""),
    )
    await client.connect()
    if not await client.is_user_authorized():
        print("Сессия не авторизована — сначала выполните scripts/tg_login.py")
        await client.disconnect()
        return 1

    me = await client.get_me()
    print(f"Аккаунт: {me.first_name or ''} {me.last_name or ''} (id {me.id})")

    filters = await client(functions.messages.GetDialogFiltersRequest())
    all_filters = chatlist_filters(filters)

    target_filters = []
    if args.folder:
        wanted = args.folder.strip().lower()
        for filt in all_filters:
            if filter_title(filt).strip().lower() == wanted:
                target_filters.append(filt)
        if not target_filters:
            print(f"Папка «{args.folder}» не найдена. Доступные:")
            for filt in all_filters:
                print(f"  id={getattr(filt, 'id', '?')} «{filter_title(filt)}»")
            await client.disconnect()
            return 2
    else:
        target_filters = list(all_filters)

    bot = None
    if args.add_bot:
        try:
            bot = await client.get_entity(BOT_USERNAME)
        except Exception as exc:  # noqa: BLE001
            print(f"Не удалось получить бота {BOT_USERNAME}: {exc}")
            await client.disconnect()
            return 3
        bot_label = getattr(bot, "title", "") or " ".join(
            part for part in (getattr(bot, "first_name", ""), getattr(bot, "last_name", "")) if part
        )
        print(f"Бот: {bot_label} (id {bot.id})")

    for filt in target_filters:
        peers = list(filt.include_peers or [])
        print(f"\n=== Папка «{filter_title(filt)}» (id {getattr(filt, 'id', '?')}): {len(peers)} чатов ===")
        for peer in peers:
            try:
                entity = await client.get_entity(peer)
            except Exception as exc:  # noqa: BLE001
                print(f"  ! не удалось открыть чат: {exc}")
                continue

            title = getattr(entity, "title", "")
            username = getattr(entity, "username", "") or ""
            kind = "канал" if isinstance(entity, types.Channel) and entity.broadcast else (
                "группа" if isinstance(entity, types.Channel) else "чат"
            )
            is_admin = getattr(entity, "admin_rights", None) is not None
            can_add = bool(getattr(entity, "admin_rights", None) and entity.admin_rights.add_admins)
            print(
                f"  - {title} | @{username or '-'} | {kind} | id={entity.id} | "
                f"вы админ: {'да' if is_admin else 'нет'}"
                f"{' (можете добавлять админов)' if can_add else ''}"
            )

            if not args.add_bot or bot is None:
                continue
            if not isinstance(entity, types.Channel):
                print("    пропуск: не канал/группа")
                continue
            if not is_admin:
                print("    пропуск: вы не администратор этого чата")
                continue
            if not can_add:
                print("    пропуск: у вас нет права добавлять администраторов")
                continue
            try:
                await client(
                    functions.channels.EditAdminRequest(
                        channel=entity,
                        user_id=bot,
                        admin_rights=admin_rights(),
                        rank="",
                    )
                )
                print("    -> бот назначен администратором")
            except Exception as exc:  # noqa: BLE001
                print(f"    ! не удалось назначить: {type(exc).__name__}: {exc}")

    await client.disconnect()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Папки Telegram и назначение бота админом")
    parser.add_argument("--folder", default="", help="имя папки, например Лиды")
    parser.add_argument("--list", action="store_true", help="только показать состав")
    parser.add_argument("--add-bot", action="store_true", help="назначить бота администратором")
    args = parser.parse_args()
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    sys.exit(main())
