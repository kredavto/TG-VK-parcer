"""Добавление @kontakty_VK_bot в публичные группы папки Telegram.

Назначить бота администратором может только админ чата. Если вы не админ,
Telegram всё равно разрешает добавить бота в публичную группу — через
channels.joinChannel от имени самого бота. После этого бот видит новые
сообщения в чате (Bot API getUpdates) и работает бот-бэкенд.

Примеры:
    python scripts/tg_bot_join.py --folder "Лиды"
    python scripts/tg_bot_join.py --folder "Лиды" --dry-run

Требуется CH_TELEGRAM_BOT_TOKEN в .env. Секреты не печатаются.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from contact_harvester.config import load_dotenv, load_config  # noqa: E402

load_dotenv(ROOT / ".env")


async def join_public_chats(token: str, folder: str, dry_run: bool) -> int:
    from telethon import TelegramClient, errors, functions, types

    cfg = load_config()
    api_id = int(os.environ.get("CH_TELEGRAM_API_ID", "0"))
    api_hash = os.environ.get("CH_TELEGRAM_API_HASH", "")
    bot_username = cfg.telegram_bot_username

    # Копия сессии: основной файл может быть занят параллельным сбором.
    import shutil

    live_session = ROOT / "data" / "tg_user.session"
    work_session = ROOT / "data" / "tg_user_list.session"
    if live_session.exists():
        shutil.copyfile(live_session, work_session)

    user_client = TelegramClient(str(work_session), api_id, api_hash)
    await user_client.connect()
    if not await user_client.is_user_authorized():
        print("Сессия не авторизована — выполните scripts/tg_qr_login.py")
        await user_client.disconnect()
        return 1

    filters = await user_client(functions.messages.GetDialogFiltersRequest())
    wanted = folder.strip().lower()
    peers: list[object] = []
    for filt in filters.filters:
        if not hasattr(filt, "include_peers"):
            continue
        title = getattr(filt, "title", "")
        text = getattr(title, "text", None)
        title_text = text if isinstance(text, str) else str(title or "")
        if title_text.strip().lower() == wanted:
            peers = list(filt.include_peers or [])
    if not peers:
        print(f"Папка «{folder}» не найдена")
        await user_client.disconnect()
        return 2

    # Сущности чатов резолвим, пока клиент пользователя подключён.
    entities: list[object] = []
    for peer in peers:
        try:
            entities.append(await user_client.get_entity(peer))
        except Exception:  # noqa: BLE001 - чат мог быть недоступен
            continue
    bot_id = int(token.split(":", 1)[0])

    # InputUser бота для запросов от пользовательской сессии.
    try:
        bot_input = await user_client.get_input_entity(bot_username)
    except Exception as exc:  # noqa: BLE001
        print(f"Не удалось получить {bot_username} в сессии пользователя: {type(exc).__name__}")
        await user_client.disconnect()
        return 3

    bot_client = TelegramClient(
        str(ROOT / "data" / f"tg_bot_admin_{bot_username.lstrip('@')}.session"),
        api_id,
        api_hash,
    )
    await bot_client.start(bot_token=token)
    try:
        me = await bot_client.get_me()
        print(f"Бот: @{me.username} (id {me.id})")

        for entity in entities:
            title = getattr(entity, "title", "") or ""
            username = getattr(entity, "username", "") or ""

            if not isinstance(entity, types.Channel):
                # Обычный чат (не супергруппа): участник может добавить бота сам.
                if isinstance(entity, types.Chat):
                    if dry_run:
                        print(f"  - {title}: будет попытка добавления бота в чат")
                        continue
                    try:
                        await user_client(
                            functions.messages.AddChatUserRequest(
                                chat_id=entity.id, user_id=bot_input, fwd_limit=0
                            )
                        )
                        print(f"  - {title}: бот добавлен в чат")
                    except errors.UserAlreadyParticipantError:
                        print(f"  - {title}: бот уже состоит в чате")
                    except errors.RPCError as exc:
                        print(f"  - {title}: {type(exc).__name__}: {exc}")
                else:
                    print(f"  - {title or username}: пропуск (не канал/группа)")
                continue

            if not username:
                print(f"  - {title}: пропуск (приватный чат, нужен @username)")
                continue

            try:
                chat = await bot_client.get_input_entity(username)
            except Exception as exc:  # noqa: BLE001
                print(f"  - {title} (@{username}): не удалось разрешить — {type(exc).__name__}")
                continue

            if dry_run:
                print(f"  - {title} (@{username}): будет попытка входа")
                continue

            try:
                await bot_client(functions.channels.JoinChannelRequest(channel=chat))
                print(f"  - {title} (@{username}): бот добавлен в чат")
            except errors.UserAlreadyParticipantError:
                print(f"  - {title} (@{username}): бот уже состоит в чате")
            except errors.ChannelPrivateError:
                print(f"  - {title} (@{username}): чат закрыт")
            except errors.RPCError as exc:
                print(f"  - {title} (@{username}): {type(exc).__name__}: {exc}")
    finally:
        await bot_client.disconnect()
        await user_client.disconnect()

    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Добавление бота в публичные группы папки")
    parser.add_argument("--folder", default="Лиды")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    token = os.environ.get("CH_TELEGRAM_BOT_TOKEN", "")
    if not token:
        print("Не задан CH_TELEGRAM_BOT_TOKEN в .env")
        return 1

    return asyncio.run(join_public_chats(token, args.folder, args.dry_run))


if __name__ == "__main__":
    sys.exit(main())
