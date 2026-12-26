"""Взять токен нового бота из переписки с @BotFather и записать его в .env.

Токен BotFather присылает в личном сообщении. Так как сессия пользователя
авторизована (MTProto), сообщение можно прочитать напрямую — токен при этом
нигде не печатается: он сразу попадает в .env.

Примеры:
    python scripts/bot_token_from_botfather.py --bot tg_vk_parcer_bot
    python scripts/bot_token_from_botfather.py --bot tg_vk_parcer_bot --dry-run
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from contact_harvester.config import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

ENV = ROOT / ".env"
TOKEN_RE = re.compile(r"\b(\d{6,12}:[A-Za-z0-9_-]{30,})\b")


def write_env(key: str, value: str) -> None:
    """Заменяет или дописывает KEY=value в .env (значение не печатается)."""
    raw = ENV.read_text(encoding="utf-8-sig") if ENV.is_file() else ""
    lines = raw.splitlines()
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        if stripped.partition("=")[0].strip() == key:
            lines[index] = f"{key}={value}"
            break
    else:
        lines.append(f"{key}={value}")
    ENV.write_text("\n".join(lines) + "\n", encoding="utf-8")


async def find_token(bot_username: str, limit: int = 200) -> tuple[str, str]:
    """Ищет токен бота в сообщениях BotFather. Возвращает (токен, дата)."""
    from telethon import TelegramClient  # type: ignore import-not-found

    client = TelegramClient(
        str(ROOT / "data" / "tg_user.session"),
        int(os.environ.get("CH_TELEGRAM_API_ID", "0")),
        os.environ.get("CH_TELEGRAM_API_HASH", ""),
    )
    await client.connect()
    try:
        if not await client.is_user_authorized():
            raise RuntimeError("Сессия не авторизована — выполните scripts/tg_qr_login.py")

        botfather = await client.get_entity("BotFather")
        needle = bot_username.lstrip("@").lower()

        async for message in client.iter_messages(botfather, limit=limit):
            text = message.message or ""
            if needle not in text.lower():
                continue
            match = TOKEN_RE.search(text)
            if not match:
                continue
            return match.group(1), (message.date.isoformat() if message.date else "")
    finally:
        await client.disconnect()

    raise RuntimeError(
        f"Токен для @{bot_username} не найден в переписке с BotFather "
        f"(проверено последних {limit} сообщений)"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Токен бота из BotFather -> .env")
    parser.add_argument("--bot", required=True, help="username бота без @")
    parser.add_argument("--dry-run", action="store_true", help="только проверить, не писать")
    args = parser.parse_args()

    try:
        token, found_at = asyncio.run(find_token(args.bot))
    except RuntimeError as exc:
        print(str(exc))
        return 1

    print(f"Токен для @{args.bot} найден в BotFather ({found_at})")
    if args.dry_run:
        print("Режим проверки: в .env ничего не записано.")
        return 0

    write_env("CH_TELEGRAM_BOT_TOKEN", token)
    write_env("CH_TELEGRAM_BOT_USERNAME", f"@{args.bot.lstrip('@')}")
    write_env("CH_TELEGRAM_BOT_STATE", f"./data/tg_bot_state_{args.bot.lstrip('@')}.json")
    print(f"Записано в .env: CH_TELEGRAM_BOT_TOKEN, CH_TELEGRAM_BOT_USERNAME, CH_TELEGRAM_BOT_STATE")
    return 0


if __name__ == "__main__":
    sys.exit(main())
