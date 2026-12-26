"""Привязать Mini App к боту через @BotFather (MTProto-сессия пользователя).

BotFather — бот с кнопками, поэтому шаги выполняются по порядку:
/newapp -> выбор бота -> название -> описание -> короткое имя -> URL,
затем /setmenubutton -> бот -> «Web App» -> URL.

Скрипт читает реплики BotFather и сам определяет, что сейчас спрашивают
(поддерживаются английские и русские формулировки). Токен бота не выводится.

Пример:
    python scripts/botfather_miniapp.py --bot tg_vk_parcer_bot --url "https://example.org/?key=..."
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from contact_harvester.config import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

BOTFATHER = "BotFather"

# Ключевые слова в репликах BotFather -> что он просит.
STAGES = [
    ("gif", ("demo gif", "send a gif", "send the gif")),
    ("photo", ("upload a photo", "send a photo", "photo, 640")),
    ("button_title", ("title to be displayed",)),
    ("bot_text", ("send me the new", "new description", "'about' text")),
    ("title", ("enter a title", "enter the title")),
    ("description", ("short description", "enter a description")),
    ("short_name", ("choose a short name", "enter a short name")),
    ("url", ("send me the web app url", "web app url", "url that will be opened", "enter the url")),
]


def stage_of(text: str) -> str | None:
    """Определяет, какой шаг сейчас просит BotFather."""
    lowered = (text or "").lower()
    for name, markers in STAGES:
        if any(marker in lowered for marker in markers):
            return name
    return None


def describe(message) -> str:
    """Текст реплики + список кнопок."""
    lines: list[str] = []
    text = (message.message or "").strip()
    if text:
        lines.append(text)
    rows = getattr(message, "buttons", None) or []
    for row in rows:
        for button in row:
            lines.append(f"  [кнопка] {button.text}")
    return "\n".join(lines) if lines else "(пустое сообщение)"


async def snapshot(client, peer) -> tuple[int, str]:
    """Последнее сообщение: (id, текст)."""
    messages = await client.get_messages(peer, limit=1)
    if not messages:
        return 0, ""
    return messages[0].id, (messages[0].message or "")


async def wait_reply(client, peer, after_id: int, after_text: str, timeout: int = 60):
    """Ждёт ответ BotFather: новое сообщение ИЛИ правка прежнего.

    BotFather часто не пишет новое сообщение, а редактирует предыдущее
    (например, после выбора бота меняется список кнопок).
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        messages = await client.get_messages(peer, limit=6)
        # Свои отправленные сообщения пропускаем — ждём именно реплику BotFather.
        fresh = [
            message
            for message in messages
            if message.id > after_id and not getattr(message, "out", False)
        ]
        if fresh:
            return fresh[-1]
        for message in messages:
            if message.id == after_id and (message.message or "") != after_text:
                return message
        await asyncio.sleep(1.5)
    raise TimeoutError("BotFather не ответил вовремя")


async def click_button(client, peer, message, needle: str) -> None:
    """Кликает по кнопке, в тексте которой есть needle."""
    rows = getattr(message, "buttons", None) or []
    for row in rows:
        for button in row:
            if needle.lower() in (button.text or "").lower():
                # В Telethon 1.46 click() ждёт индекс или data кнопки.
                if button.data is not None:
                    await message.click(data=button.data)
                else:
                    await message.click(text=button.text)
                return
    available = [b.text for row in rows for b in row]
    raise RuntimeError(f"Кнопка «{needle}» не найдена. Доступны: {available}")


async def run(args) -> int:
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

        botfather = await client.get_entity(BOTFATHER)
        needle = args.bot.lstrip("@").lower()

        async def send(text: str):
            mark_id, mark_text = await snapshot(client, botfather)
            await client.send_message(botfather, text)
            reply = await wait_reply(client, botfather, mark_id, mark_text)
            print(f"Бот: {text}")
            print(describe(reply))
            print("-" * 60)
            return reply

        async def press(message, needle: str):
            """Кликает по кнопке и ждёт реакции (новое сообщение или правка)."""
            await click_button(client, botfather, message, needle)
            reply = await wait_reply(
                client, botfather, message.id, message.message or ""
            )
            print(describe(reply))
            print("-" * 60)
            return reply

        async def ask_and_answer(reply, answers: dict[str, str]) -> None:
            """Отвечает на текущий вопрос BotFather нужным текстом."""
            for _ in range(8):
                stage = stage_of(reply.message or "")
                if stage is None:
                    return
                if stage == "photo":
                    photo = ROOT / "data" / "miniapp_logo.png"
                    if not photo.exists():
                        raise RuntimeError(
                            "Нет картинки для Mini App — выполните scripts/make_miniapp_logo.py"
                        )
                    mark_id, mark_text = await snapshot(client, botfather)
                    await client.send_file(botfather, str(photo))
                    reply = await wait_reply(client, botfather, mark_id, mark_text)
                    print(f"Бот: [фото] {photo.name}")
                    print(describe(reply))
                    print("-" * 60)
                    continue
                if stage not in answers:
                    return
                text = answers[stage]
                mark_id, mark_text = await snapshot(client, botfather)
                await client.send_message(botfather, text)
                reply = await wait_reply(client, botfather, mark_id, mark_text)
                print(f"Бот: {text}")
                print(describe(reply))
                print("-" * 60)

        answers = {
            "title": args.title,
            "button_title": args.button_title,
            "description": args.description,
            "short_name": args.short_name,
            "url": args.url,
            "gif": "/empty",
            "bot_text": args.bot_text,
        }

        if args.command == "newapp":
            reply = await send("/newapp")
            # Шаг выбора бота: нажимаем кнопку с нужным username.
            if stage_of(reply.message or "") is None:
                reply = await press(reply, needle)
            await ask_and_answer(reply, answers)

        elif args.command == "setmenubutton":
            reply = await send("/setmenubutton")
            if stage_of(reply.message or "") is None:
                reply = await press(reply, needle)
                # Выбираем пункт «Web App» / «Open Web App».
                for marker in ("web app", "веб-прилож", "open web"):
                    rows = getattr(reply, "buttons", None) or []
                    found = any(
                        marker in (button.text or "").lower()
                        for row in rows for button in row
                    )
                    if found:
                        reply = await press(reply, marker)
                        break
            await ask_and_answer(reply, answers)

        elif args.command == "continue":
            # Продолжаем незавершённый диалог: берём последнюю реплику BotFather.
            messages = await client.get_messages(botfather, limit=5)
            reply = None
            for message in messages:
                if not getattr(message, "out", False):
                    reply = message
                    break
            if reply is None:
                print("Свежих сообщений от BotFather нет")
                return 1
            print(describe(reply))
            print("-" * 60)
            # Если BotFather ждёт нажатия кнопки (выбор пункта меню) — нажимаем.
            if stage_of(reply.message or "") is None:
                for marker in ("web app", "веб-прилож", "open web"):
                    rows = getattr(reply, "buttons", None) or []
                    if any(
                        marker in (button.text or "").lower()
                        for row in rows for button in row
                    ):
                        reply = await press(reply, marker)
                        break
            await ask_and_answer(reply, answers)

        elif args.command == "list":
            reply = await send("/listapps")
            if stage_of(reply.message or "") is None:
                await press(reply, needle)

        elif args.command == "about":
            reply = await send("/setabouttext")
            if stage_of(reply.message or "") is None:
                reply = await press(reply, needle)
            await ask_and_answer(reply, answers)

        elif args.command == "description":
            reply = await send("/setdescription")
            if stage_of(reply.message or "") is None:
                reply = await press(reply, needle)
            await ask_and_answer(reply, answers)

        else:
            print(f"Неизвестная команда: {args.command}")
            return 1

        print("Готово.")
        return 0
    finally:
        await client.disconnect()


def main() -> int:
    parser = argparse.ArgumentParser(description="Mini App и меню-кнопка через BotFather")
    parser.add_argument("--bot", required=True, help="username бота без @")
    parser.add_argument(
        "--command",
        default="newapp",
        choices=["newapp", "continue", "setmenubutton", "list", "about", "description"],
    )
    parser.add_argument("--title", default="Контакты TG&VK")
    parser.add_argument("--button-title", default="Контакты")
    parser.add_argument(
        "--bot-text",
        default=(
            "Сборщик контактов из Telegram и VK. "
            "Кнопка «Контакты» внизу открывает Mini App с собранной базой."
        ),
    )
    parser.add_argument("--description", default="Собранные контакты из Telegram и VK")
    parser.add_argument("--short-name", default="contacts")
    parser.add_argument("--url", required=True, help="публичный URL Mini App")
    args = parser.parse_args()

    try:
        return asyncio.run(run(args))
    except Exception as exc:  # noqa: BLE001 - показываем причину без трейса
        print(f"Ошибка: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
