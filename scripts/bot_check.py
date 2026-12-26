"""Проверка настроек бота через Bot API (токен не выводится).

Показывает: кнопку меню, имя, описание, команды. Токен читается из .env
и используется только внутри запроса — в вывод не попадает.
"""

from __future__ import annotations

import json
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from contact_harvester.config import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

import os  # noqa: E402

TOKEN = os.environ.get("CH_TELEGRAM_BOT_TOKEN", "")
USERNAME = os.environ.get("CH_TELEGRAM_BOT_USERNAME", "").lstrip("@")

if not TOKEN:
    print("Токен бота не задан в .env")
    sys.exit(1)


def call(method: str, payload: dict | None = None) -> dict:
    url = f"https://api.telegram.org/bot{TOKEN}/{method}"
    data = json.dumps(payload).encode("utf-8") if payload else None
    request = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return json.loads(exc.read().decode("utf-8"))


def main() -> int:
    print(f"Бот: @{USERNAME}")

    menu = call("getChatMenuButton")
    print("Кнопка меню (по умолчанию):", json.dumps(menu.get("result"), ensure_ascii=False))

    menu = call("getChatMenuButton", {"chat_id": f"@{USERNAME}"})
    print("Кнопка меню (в чате бота):", json.dumps(menu.get("result"), ensure_ascii=False))

    info = call("getMe")
    result = info.get("result") or {}
    print("Имя бота:", result.get("first_name"), "| username:", result.get("username"))

    about = call("getMyDescription")
    print("Описание (в чате):", json.dumps(about.get("result"), ensure_ascii=False))

    profile = call("getMyAboutText")
    print("О профиле:", json.dumps(profile.get("result"), ensure_ascii=False))

    commands = call("getMyCommands")
    print("Команды:", json.dumps(commands.get("result"), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
