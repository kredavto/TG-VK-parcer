"""Канал публикации текущего адреса туннеля.

Адрес https-туннеля Cloudflare меняется при каждом перезапуске, а опубликованный
сайт статический — он не может узнать новый адрес сам. Поэтому компьютер
публикует адрес в публичный канал ntfy.sh, а страница Mini App читает его при
открытии. Имя канала (topic) — случайное, оно само по себе и есть «адрес канала»;
секретов в канал не уходит: только публичный адрес туннеля, доступ к серверу
всё равно требует ключа.

    python scripts/setup_discovery.py           # создать канал (один раз)
    python scripts/setup_discovery.py --show    # показать текущий канал
    python scripts/setup_discovery.py --publish # опубликовать адрес из data/tunnel_url.txt
"""

from __future__ import annotations

import argparse
import re
import secrets
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOPIC_FILE = ROOT / "data" / "discovery_topic.txt"
URL_FILE = ROOT / "data" / "tunnel_url.txt"
PAGE = ROOT / "miniapp" / "index.html"

MARKER = "const DISCOVERY_TOPIC ="
PATTERN = re.compile(r"^const DISCOVERY_TOPIC = '[^']*';$", re.MULTILINE)
URL_OK = re.compile(r"^https://[a-z0-9][a-z0-9-]*\.trycloudflare\.com$")


def read_topic() -> str:
    return TOPIC_FILE.read_text(encoding="utf-8").strip() if TOPIC_FILE.exists() else ""


def write_topic(topic: str) -> None:
    TOPIC_FILE.parent.mkdir(parents=True, exist_ok=True)
    TOPIC_FILE.write_text(topic + "\n", encoding="utf-8")


def patch_page(topic: str) -> bool:
    """Вписать имя канала в страницу Mini App (константа DISCOVERY_TOPIC)."""
    if not PAGE.exists():
        return False
    text = PAGE.read_text(encoding="utf-8")
    line = f"{MARKER} '{topic}';"
    if PATTERN.search(text):
        new_text = PATTERN.sub(line, text, count=1)
    else:
        anchor = "const DEFAULT_API_BASE = 'http://127.0.0.1:8899';"
        if anchor not in text:
            return False
        new_text = text.replace(anchor, anchor + "\n" + line, 1)
    if new_text == text:
        return True
    PAGE.write_text(new_text, encoding="utf-8")
    return True


def publish(topic: str, address: str) -> bool:
    request = urllib.request.Request(
        f"https://ntfy.sh/{topic}",
        data=address.encode("utf-8"),
        # Без заголовка Cache: no — сообщение должно попасть в кэш, иначе
        # страница на телефоне не прочитает его через ?poll=1.
        headers={"Title": "Contact Harvester"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status == 200
    except (urllib.error.URLError, OSError):
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description="Канал публикации адреса туннеля")
    parser.add_argument("--show", action="store_true", help="показать текущий канал")
    parser.add_argument("--publish", action="store_true", help="опубликовать адрес туннеля")
    parser.add_argument("--new", action="store_true", help="создать новый канал")
    args = parser.parse_args()

    topic = read_topic()
    if args.show:
        print("канал:", topic or "не создан")
        return 0

    if args.new or not topic:
        topic = "ch-" + secrets.token_hex(8)
        write_topic(topic)
        if patch_page(topic):
            print("канал создан и вписан в miniapp/index.html:", topic)
        else:
            print("канал создан:", topic, "— вписать в страницу не удалось")
        return 0

    if args.publish:
        if not URL_FILE.exists():
            print("нет data/tunnel_url.txt — туннель не запущен")
            return 1
        address = URL_FILE.read_text(encoding="utf-8").strip()
        if not URL_OK.match(address):
            print("адрес туннеля выглядит неверно:", address)
            return 1
        ok = publish(topic, address)
        print("опубликовано:" if ok else "не удалось опубликовать:", address)
        return 0 if ok else 1

    if patch_page(topic):
        print("канал вписан в страницу:", topic)
    else:
        print("не удалось вписать канал в страницу")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
