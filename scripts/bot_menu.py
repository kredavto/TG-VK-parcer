"""Кнопка меню бота: открывать Mini App прямо на сервере сбора.

Зачем: адрес https-туннеля cloudflared меняется при каждом перезапуске.
Если кнопка «Открыть приложение» в Telegram ведёт на опубликованный сайт,
то телефон увидит в снимке старый адрес туннеля и не достучится до сервера.
Поэтому бот ставит в меню адрес живого туннеля с ключом:

    https://<туннель>/?key=<КЛЮЧ>

Страница и API оказываются на одном origin — смешанного содержимого нет,
и снимок (host) расшифровывается: origin — https.

    python scripts/bot_menu.py                 # показать текущую кнопку
    python scripts/bot_menu.py --set            # поставить адрес из data/tunnel_url.txt
    python scripts/bot_menu.py --set <url>      # поставить конкретный адрес
    python scripts/bot_menu.py --reset          # убрать кнопку
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENV_FILE = ROOT / ".env"
KEY_FILE = ROOT / "data" / "miniapp_key.txt"
URL_FILE = ROOT / "data" / "tunnel_url.txt"
SITE_FILE = ROOT / "data" / "site_url.txt"
APP_HTML = ROOT / "miniapp" / "index.html"
MENU_TEXT = "Открыть приложение"


def app_version() -> str:
    """Версия страницы Mini App из miniapp/index.html.

    Telegram кэширует страницу по адресу: если адрес не менялся, на телефоне
    может остаться старый код. Поэтому в адрес кнопки добавляется v=<версия> —
    при обновлении страницы адрес меняется и Telegram загружает её заново.
    """
    try:
        text = APP_HTML.read_text(encoding="utf-8")
    except OSError:
        return ""
    match = re.search(r"APP_VERSION\s*=\s*['\"]([^'\"]+)['\"]", text)
    return match.group(1).strip() if match else ""


def published_version(address: str, timeout: int = 15) -> str:
    """Версия страницы по опубликованному адресу.

    Нужна, чтобы кнопка вела на страницу, умеющую найти сервер сбора: пока
    сайт не обновлён, старая версия ищет только адреса Cloudflare, которых
    больше нет. Если версия сайта отстаёт — ставим кнопку на живой туннель,
    где страница всегда свежая (сервер отдаёт её из файла).
    """
    if not address:
        return ""
    try:
        request = urllib.request.Request(address, headers={"User-Agent": "contact-harvester"})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            text = response.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, OSError, ValueError):
        return ""
    match = re.search(r"APP_VERSION\s*=\s*['\"]([^'\"]+)['\"]", text)
    return match.group(1).strip() if match else ""


def tunnel_alive(address: str, timeout: int = 30) -> bool:
    """Отвечает ли туннель прямо сейчас.

    Проверку живого адреса берём у супервизора: он умеет обходить заглушку
    в локальном DNS (домены туннелей там отдаются как 0.0.0.0).
    """
    if not address:
        return False
    try:
        sys.path.insert(0, str(ROOT / "scripts"))
        from supervisor import address_alive  # noqa: PLC0415

        return bool(address_alive(address, timeout=timeout))
    except Exception:  # noqa: BLE001 - проверка не обязательна
        return False


def choose_address() -> str:
    """Адрес для кнопки: сайт, если он свежий, иначе — живой туннель."""
    site = read_text(SITE_FILE)
    tunnel = read_text(URL_FILE)
    current = app_version()
    remote = published_version(site)
    if site and remote and current and remote == current:
        return site
    if tunnel:
        if tunnel_alive(tunnel):
            return tunnel
        print(f"туннель {tunnel} не отвечает — ставлю опубликованный сайт")
    if site and remote and current and remote != current:
        print(f"опубликованный сайт старее ({remote} < {current}) — обновите его")
    return site or tunnel


def read_text(path: Path) -> str:
    """Прочитать файл, убрав BOM и переводы строк."""
    if not path.exists():
        return ""
    return path.read_text(encoding="utf-8-sig").strip()


def read_token() -> str:
    if not ENV_FILE.exists():
        raise SystemExit("нет файла .env")
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("CH_TELEGRAM_BOT_TOKEN"):
            _, _, value = line.partition("=")
            return value.strip().strip('"').strip("'")
    raise SystemExit("в .env нет CH_TELEGRAM_BOT_TOKEN")


def read_key() -> str:
    if not KEY_FILE.exists():
        raise SystemExit("нет файла data/miniapp_key.txt")
    return KEY_FILE.read_text(encoding="utf-8").strip()


def api(token: str, method: str, payload: dict | None = None) -> dict:
    url = f"https://api.telegram.org/bot{token}/{method}"
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        return {"ok": False, "error_code": exc.code, "description": detail[:400]}
    except urllib.error.URLError as exc:
        return {"ok": False, "description": f"сеть недоступна: {exc.reason}"}


def app_url(address: str, key: str) -> str:
    address = address.strip().rstrip("/")
    if not address:
        raise SystemExit("пустой адрес")
    version = app_version()
    tail = f"&v={version}" if version else ""
    if "?" in address:
        head, _, query = address.partition("?")
        query = re.sub(r"(^|&)v=[^&]*", "", query).strip("&")
        return f"{head}/?{query}&key={key}{tail}"
    return f"{address}/?key={key}{tail}"


def describe(result: dict) -> str:
    if not result.get("ok"):
        return "ошибка: " + str(result.get("description", result))[:300]
    payload = result.get("result")
    if not isinstance(payload, dict):
        return "кнопка обновлена" if payload else "кнопка сброшена"
    # getChatMenuButton отдаёт саму кнопку, setChatMenuButton — true.
    button = payload.get("menu_button") if "menu_button" in payload else payload
    if not isinstance(button, dict):
        return "кнопки нет (по умолчанию)"
    if button.get("type") == "web_app":
        web = button.get("web_app") or {}
        url = web.get("url", "")
        masked = re.sub(r"key=[^&]+", "key=***", url)
        return f"кнопка «{button.get('text', '')}» → {masked}"
    if button.get("type") == "commands":
        return "кнопка → список команд"
    return "кнопки нет (по умолчанию)"


def main() -> int:
    parser = argparse.ArgumentParser(description="Кнопка меню бота → Mini App")
    parser.add_argument("--set", dest="set_url", nargs="?", const="", default=None,
                        help="поставить кнопку (адрес из data/tunnel_url.txt)")
    parser.add_argument("--reset", action="store_true", help="убрать кнопку")
    parser.add_argument("--text", default=MENU_TEXT, help="надпись на кнопке")
    args = parser.parse_args()

    token = read_token()
    if args.reset:
        result = api(token, "setChatMenuButton",
                     {"menu_button": {"type": "default"}})
        print("кнопка сброшена:", describe(result))
        return 0 if result.get("ok") else 1

    if args.set_url is not None:
        address = args.set_url.strip()
        if not address:
            # Предпочитаем опубликованный сайт — он не меняется, а живой адрес
            # туннеля приложение узнаёт из канала публикации. Но если сайт
            # устарел (страница не умеет найти сервер), ставим сам туннель.
            address = choose_address()
            if not address:
                raise SystemExit("нет data/site_url.txt и data/tunnel_url.txt — нечего ставить")
        url = app_url(address, read_key())
        result = api(token, "setChatMenuButton", {
            "menu_button": {
                "type": "web_app",
                "text": args.text,
                "web_app": {"url": url},
            },
        })
        print("кнопка обновлена:", describe(result))
        if result.get("ok"):
            print(f"адрес: {url.split('key=')[0]}key=***")
        return 0 if result.get("ok") else 1

    result = api(token, "getChatMenuButton")
    print("текущая кнопка:", describe(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
