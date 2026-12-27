"""Локальный сервер Mini App: статика + API сбора контактов.

Mini App — статическая страница, поэтому парсить она сама не может: нужен
живой backend. Этот скрипт поднимает сервер, который отдаёт приложение и
выполняет сбор по ссылкам, добавленным в интерфейсе.

    python scripts/serve_miniapp.py                  # http://127.0.0.1:8899/
    python scripts/serve_miniapp.py --host 0.0.0.0   # доступ с телефона (LAN)
    python scripts/serve_miniapp.py --port 8899 --limit 300

API:
    GET    /api/status          — состояние базы и список целей
    POST   /api/targets         — {"tg": [...], "vk": [...]}; с "replace": true список
                                 заменяется целиком, "removed" — удалённые цели
                                 (их данные вычищаются из баз)
    POST   /api/clear           — очистить список целей
    POST   /api/collect         — {"limit": 300} — начать парсинг
    GET    /api/collect?limit=… — то же самое без тела запроса: запасной путь для
                                 телефона (обычный GET не требует
                                 предварительного OPTIONS-запроса)
    GET    /api/contacts.csv    — выгрузка контактов последнего парсинга (файл для
                                 скачивания)
    GET    /api/contacts.xlsx   — то же в формате Excel: отдельные листы по видам
                                 контактов (телефоны, Telegram ID, VK и др.)
    POST   /api/export/send     — {"kind": "csv"|"xlsx", "init_data": "…"} — бот присылает
                                 выгрузку в чат Telegram: файл приходит на то устройство,
                                 где нажали кнопку (подпись initData проверяется токеном бота)

После завершённого парсинга выгрузка уходит в Telegram сама — тому, кто уже
получал файл кнопкой (или на адрес из CH_AUTO_EXPORT_CHAT_ID). Настройки:
CH_AUTO_EXPORT (on/off), CH_AUTO_EXPORT_KIND (csv|xlsx|both).

В файл выгрузки попадает только последний парсинг (data/last_run.db), а не вся
накопленная база. Контакты, где указан только адрес сайта, и ссылки на YouTube
в файл не добавляются. Счётчики файла отдаются в /api/status → export.
Сбор идёт в data/live.db, после чего базы сливаются в data/contacts.db —
накопленная база остаётся в дашборде и в общей статистике.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import hmac
import io
import json
import logging
import os
import re
import secrets
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

# Журнал сбора виден в data/serve_miniapp.log: прогон идёт долго, и по
# сообщениям источника видно, на каком этапе он сейчас.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    stream=sys.stdout,
)
logging.getLogger("telethon").setLevel(logging.WARNING)

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from contact_harvester.config import load_config, load_dotenv  # noqa: E402
from contact_harvester.exporters import CONTACT_FIELDS  # noqa: E402
from contact_harvester.pipeline import Collector, load_suppressions  # noqa: E402
from contact_harvester.storage import Storage  # noqa: E402

WEB_DIR = ROOT / "miniapp"
DATA_DIR = ROOT / "data"
TARGETS_FILE = DATA_DIR / "miniapp_targets.json"
EXCLUDED_FILE = DATA_DIR / "excluded_sources.json"
MINIAPP_KEY_FILE = DATA_DIR / "miniapp_key.txt"
TUNNEL_FILE = DATA_DIR / "tunnel_url.txt"
NGROK_URL_FILE = DATA_DIR / "ngrok_url.txt"
LIVE_DB = DATA_DIR / "live.db"
LAST_RUN_DB = DATA_DIR / "last_run.db"
MERGED_DB = DATA_DIR / "contacts.db"
SOURCE_DBS = [DATA_DIR / "vk.db", DATA_DIR / "tg.db", LIVE_DB]

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
}

# Версия страницы Mini App. Приложение сверяет её со своей: если страница на
# телефоне старше серверной, оно предлагает обновиться (Telegram кэширует
# страницу и без новой версии показывает старый код).
APP_VERSION = "3.14"


def _utc_now_iso() -> str:
    """Время в UTC с явным поясовым смещением.

    Раньше здесь было datetime.now().isoformat() — время без указания пояса.
    Браузер читает такую метку как местное время телефона, и таймер «Идёт
    парсинг (N мин)» врал на разницу часов между сервером и телефоном.
    """
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

# Статистику считает фоновый поток, а запрос /api/status отдаёт последний
# готовый снимок. Раньше каждый опрос (а приложение спрашивает статус каждые
# 2,5 секунды) читал 96-мегабайтную базу — на загруженной машине ответ
# занимал десятки секунд, и телефон показывал «Failed to fetch».
STATS_REFRESH_SECONDS = 10.0
# Сколько первый запрос ждёт готовый снимок, прежде чем отдать нули.
STATS_FIRST_WAIT_SECONDS = 3.0
# Снимок на диске: после перезапуска сервера дашборд сразу показывает
# последние известные цифры, а не пустые значения.
STATS_CACHE_FILE = DATA_DIR / "stats_cache.json"
# Кому и в каком формате присылать выгрузку после парсинга. Пополняется само,
# когда пользователь нажимает «Прислать в Telegram», и читается при старте.
AUTO_EXPORT_FILE = DATA_DIR / "auto_export.json"

# В выгрузку не попадают контакты, где указан только адрес сайта.
EXCLUDED_EXPORT_KINDS = ("website",)
#: Похожий на настоящий публичный адрес — мусор в файле адреса не отдаём.
TUNNEL_URL_OK = re.compile(r"^https://[a-z0-9][a-z0-9.\-]*(:\d+)?/?$", re.IGNORECASE)
# Ссылки на YouTube (в том числе трансляции) в выгрузку контактов не попадают.
YOUTUBE_LINK = re.compile(
    r"(?:^|//|\.)(?:www\.|m\.|music\.)?(?:youtube\.com|youtu\.be)(?:[/?#]|$)",
    re.IGNORECASE,
)


#: Telegram резервирует имена пользователей, оканчивающиеся на «bot», под ботов.
#: Такие контакты — служебные, в выборку людей они не попадают.
BOT_USERNAME_SUFFIX = "bot"
#: Виды контактов, у которых имя пользователя проверяется на «бот».
BOT_CHECKED_KINDS = ("telegram", "telegram_id", "messenger", "vk")


def _is_youtube_link(row: dict) -> bool:
    """Похоже ли значение контакта на ссылку YouTube."""
    for key in ("normalized", "value", "display"):
        text = str(row.get(key) or "").strip()
        if text and YOUTUBE_LINK.search(text):
            return True
    return False


def _is_link_row(row: dict) -> bool:
    """Ссылка, а не контакт: адрес сайта или видео с YouTube.

    Такие находки раньше молча выбрасывались из выгрузки — из-за этого файл
    канала-рассылки (где почти все находки — ссылки) выходил почти пустым.
    Теперь они попадают в отдельный лист и помечаются в CSV.
    """
    if str(row.get("kind") or "") in EXCLUDED_EXPORT_KINDS:
        return True
    return _is_youtube_link(row)


def _is_bot_contact(row: dict) -> bool:
    """Похож ли контакт на бота.

    Telegram резервирует имена пользователей, оканчивающиеся на «bot», под
    ботов — это надёжный признак, даже когда флаг бота не пришёл. Смотрим
    только имя пользователя: подписи вроде «Robot» под правило не попадают.
    """
    if str(row.get("kind") or "") not in BOT_CHECKED_KINDS:
        return False
    name = str(row.get("tg_username") or "").strip().lstrip("@").lower()
    if not name:
        name = str(row.get("normalized") or "").strip().lstrip("@").lower()
    if not name or not re.fullmatch(r"[a-z0-9_]{2,}", name):
        return False
    return name.endswith(BOT_USERNAME_SUFFIX)


def _is_city_or_free_phone(row: dict) -> bool:
    """Городской или бесплатный телефон — в выборке он не нужен.

    В России мобильные номера начинаются с кода 9xx (912, 926, 999...), а
    городские (495, 499, 812...) и бесплатные (800) — с других. В выборку
    берём только мобильные.
    """
    if str(row.get("kind") or "") != "phone":
        return False
    digits = re.sub(r"\D", "", str(row.get("normalized") or row.get("value") or ""))
    if not digits.startswith("7") or len(digits) < 11:
        return False
    return not digits[1:4].startswith("9")


def _keep_in_export(row: dict) -> bool:
    """Попадёт ли контакт в основные листы выгрузки.

    Кроме ссылок в отдельный лист, из выборки уходят боты и городские
    (в том числе бесплатные) телефоны: нужны живые люди с мобильными.
    """
    if _is_link_row(row):
        return False
    if _is_bot_contact(row):
        return False
    if _is_city_or_free_phone(row):
        return False
    return True


# Листы книги по видам контактов: (название листа, вид контакта).
EXPORT_SHEETS: tuple[tuple[str, str], ...] = (
    ("Телефоны", "phone"),
    ("Telegram ID", "telegram"),
    ("Telegram по ID", "telegram_id"),
    ("VK", "vk"),
    ("Email", "email"),
    ("Мессенджеры", "messenger"),
)
# Первые три вкладки создаются всегда — даже когда строк на них нет.
ALWAYS_EXPORT_KINDS = ("phone", "telegram", "vk")

_EMPTY_LAST_RUN = {
    "contacts": 0,
    "sources": 0,
    "items": 0,
    "links": 0,
    "by_platform": [],
    "top_chats": [],
    "at": "",
}
_EMPTY_TOTALS = {"contacts": 0, "sources": 0, "items": 0, "links": 0}


def _read_only(db_path: Path) -> sqlite3.Connection:
    """Соединение с базой только для чтения.

    Обычное открытие через Storage создаёт таблицы и индексы (а значит берёт
    блокировку на запись) — на большой базе это занимает секунды и мешает
    сбору. Статистику же достаточно просто прочитать.

    Таймаут короткий: если базу прямо сейчас переписывает слияние, лучше
    отдать устаревшие цифры, чем держать ответ и заставлять телефон ждать.
    """
    conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
    conn.row_factory = sqlite3.Row
    return conn


def _counts(conn: sqlite3.Connection) -> dict:
    """Счётчики базы: контакты, элементы, привязки."""
    return {
        "contacts": int(conn.execute("SELECT COUNT(*) FROM contacts").fetchone()[0]),
        "items": int(conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]),
        "links": int(conn.execute("SELECT COUNT(*) FROM contact_items").fetchone()[0]),
    }


# --- доставка выгрузки в Telegram ---------------------------------------
TELEGRAM_API = "https://api.telegram.org"
# Подпись Telegram.WebApp живёт сутки, но страницу на телефоне держат открытой
# днями — берём неделю, чтобы не отказывать зря.
INIT_DATA_MAX_AGE = 7 * 24 * 3600


def verify_init_data(init_data: str, bot_token: str) -> dict:
    """Проверить подпись Telegram.WebApp.initData и вернуть данные пользователя.

    Алгоритм Telegram: из всех параметров (кроме hash) собираются пары
    «ключ=значение», сортируются по ключу и склеиваются переводом строки;
    секретный ключ — HMAC-SHA256 от токена бота с ключом «WebAppData».
    Подделать подпись без токена бота нельзя, поэтому по ней можно доверять
    тому, кто нажал кнопку в приложении.
    """
    fields: dict[str, str] = {}
    received = ""
    for chunk in init_data.split("&"):
        if not chunk:
            continue
        key, _, value = chunk.partition("=")
        key = unquote(key)
        value = unquote(value)
        if key == "hash":
            received = value
            continue
        fields[key] = value
    if not received:
        raise ValueError("в initData нет подписи")
    data_check_string = "\n".join(f"{key}={fields[key]}" for key in sorted(fields))
    secret = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    expected = hmac.new(secret, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received):
        raise ValueError("подпись не совпала")
    auth_date = int(fields.get("auth_date") or 0)
    if auth_date and time.time() - auth_date > INIT_DATA_MAX_AGE:
        raise ValueError("подпись устарела — откройте приложение заново")
    user = json.loads(fields.get("user") or "{}")
    if not isinstance(user, dict) or not user.get("id"):
        raise ValueError("в initData нет пользователя")
    return user


def send_document(
    bot_token: str, chat_id: int, filename: str, payload: bytes, caption: str = ""
) -> dict:
    """Отправить файл в чат Telegram через Bot API (multipart/form-data)."""
    boundary = "----ContactHarvester" + secrets.token_hex(8)
    chunks: list[bytes] = []

    def field(name: str, value: str) -> None:
        chunks.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8")
            + value.encode("utf-8")
            + b"\r\n"
        )

    field("chat_id", str(chat_id))
    if caption:
        field("caption", caption)
    chunks.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="document"; '
        f'filename="{filename}"\r\nContent-Type: application/octet-stream\r\n\r\n'.encode("utf-8")
        + payload
        + b"\r\n"
    )
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    request = urllib.request.Request(
        f"{TELEGRAM_API}/bot{bot_token}/sendDocument",
        data=b"".join(chunks),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=180) as response:
            answer = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            answer = json.loads(exc.read().decode("utf-8"))
        except (OSError, ValueError):
            raise RuntimeError(f"Telegram ответил кодом {exc.code}") from exc
        raise RuntimeError(
            str(answer.get("description") or f"Telegram ответил кодом {exc.code}")
        ) from exc
    if not answer.get("ok"):
        raise RuntimeError(str(answer.get("description") or "Telegram не принял файл"))
    return answer.get("result") or {}


def get_chat(bot_token: str, chat_id: int) -> dict:
    """Проверить, что бот может написать в этот чат (файл при этом не шлём)."""
    request = urllib.request.Request(f"{TELEGRAM_API}/bot{bot_token}/getChat?chat_id={chat_id}")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            answer = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            answer = json.loads(exc.read().decode("utf-8"))
        except (OSError, ValueError):
            raise RuntimeError(f"Telegram ответил кодом {exc.code}") from exc
        raise RuntimeError(
            str(answer.get("description") or f"Telegram ответил кодом {exc.code}")
        ) from exc
    if not answer.get("ok"):
        raise RuntimeError(str(answer.get("description") or "чат недоступен"))
    return answer.get("result") or {}


def _purge_from_db(db_path: Path, platform: str, target: str, matches_target) -> int:
    """Удаляет из базы источник (с его элементами и контактами)."""
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    removed = 0
    try:
        rows = conn.execute(
            "SELECT uid, key, url FROM sources WHERE platform = ?", (platform,)
        ).fetchall()
        for row in rows:
            if not matches_target(str(row["key"] or ""), str(row["url"] or ""), target):
                continue
            uid = row["uid"]
            conn.execute(
                "DELETE FROM contact_items WHERE item_id IN "
                "(SELECT id FROM items WHERE source_uid = ?)",
                (uid,),
            )
            conn.execute("DELETE FROM items WHERE source_uid = ?", (uid,))
            conn.execute("DELETE FROM sources WHERE uid = ?", (uid,))
            removed += 1
        # Контакты, у которых не осталось ни одной находки, тоже уходят.
        conn.execute("DELETE FROM contacts WHERE id NOT IN (SELECT contact_id FROM contact_items)")
        conn.commit()
    finally:
        conn.close()
    return removed


def coverage_rows(conn) -> list[dict]:
    """Покрытие подписчиков: сколько людей нашли из счётчика канала.

    Счётчик подписчиков Telegram отдаёт только в карточке чата, поэтому
    сравниваем найденное с ним — так видно, какой процент канала закрыт.
    """
    rows: list[dict] = []
    try:
        query = """
            SELECT s.key, s.title, s.meta,
                   (SELECT COUNT(DISTINCT ci.contact_id) FROM contact_items ci
                      JOIN items i ON i.id = ci.item_id
                     WHERE i.source_uid = s.uid) AS found
              FROM sources s
             WHERE s.meta LIKE '%participants_count%'
        """
        for row in conn.execute(query):
            try:
                meta = json.loads(row["meta"] or "{}")
            except (TypeError, ValueError):
                continue
            total = int(meta.get("participants_count") or 0)
            if total <= 0:
                continue
            found = int(row["found"] or 0)
            rows.append({
                "key": row["key"],
                "title": row["title"] or row["key"],
                "total": total,
                "found": found,
                "percent": round(min(100.0, found * 100.0 / total), 1),
            })
    except sqlite3.Error:
        return rows
    rows.sort(key=lambda item: -item["percent"])
    return rows[:12]


class Service:
    """Состояние сервера: цели, сбор, выгрузка."""

    def __init__(self, cfg, limit: int = 300, stats_worker: bool = True) -> None:
        self.cfg = cfg
        self.default_limit = limit
        self.lock = threading.Lock()
        self._targets: dict[str, list[str]] = {"tg": [], "vk": []}
        self._excluded: dict[str, list[str]] = {"tg": [], "vk": []}
        self._exports: dict[str, tuple[float, bytes]] = {}
        self._totals_cache: tuple[float, float, dict] | None = None
        self._tg_source = None
        self._vk_source = None
        self._http_client = None
        # RLock: job() зовётся из-под этой же блокировки (ответ «уже идёт»),
        # с обычным Lock такой вызов зависал навсегда и телефон не получал ответ.
        self._job_lock = threading.RLock()
        # Базы читают и переписывают разные потоки: слияние удаляет и заново
        # собирает contacts.db, а статистика и выгрузка его читают. Все операции
        # с файлами баз идут под одной блокировкой.
        self._db_lock = threading.RLock()
        self._stats_lock = threading.Lock()
        self._stats_ready = threading.Event()
        self._stats_snapshot: dict | None = None
        self._stats_thread: threading.Thread | None = None
        # Кому и какой файл уже отправляется — чтобы повторное нажатие не
        # слало выгрузку дважды.
        self._send_lock = threading.Lock()
        self._sending: set[tuple[int, str]] = set()
        self._auto_export = self._load_auto_export()
        self._job: dict = {
            "running": False,
            "limit": 0,
            "started_at": "",
            "finished_at": "",
            "error": "",
            "result": None,
            "auto_export": None,
        }
        self._load_targets()
        self._load_excluded()
        self._load_stats_cache()
        if stats_worker:
            self._ensure_stats_worker()

    # --- фоновый сбор -----------------------------------------------------
    def start_collect(self, limit: int | None = None) -> dict:
        """Запустить парсинг в фоне и вернуться сразу.

        Запрос через https-туннель живёт не дольше ~100 секунд: Cloudflare
        обрывает долгий ответ, а его страница ошибки приходит без CORS-заголовков,
        и браузер показывает «Failed to fetch». Поэтому сбор идёт в отдельном
        потоке, а приложение следит за ним через /api/status.
        """
        with self._job_lock:
            if self._job["running"]:
                # Отвечаем сразу и без вложенного захвата блокировки: раньше
                # здесь звался job() под уже взятой блокировкой, и ответ
                # «Парсинг уже идёт» не приходил вовсе.
                already = dict(self._job)
                already.setdefault("progress", {})
                return {"ok": False, "error": "Парсинг уже идёт", "job": already}
            self._job = {
                "running": True,
                "limit": int(limit or self.default_limit),
                "started_at": _utc_now_iso(),
                "finished_at": "",
                "error": "",
                "result": None,
                "auto_export": None,
            }
            job_limit = self._job["limit"]
        thread = threading.Thread(target=self._run_collect, args=(job_limit,), daemon=True)
        thread.start()
        return {"ok": True, "started": True, "job": self.job()}

    def _run_collect(self, limit: int) -> None:
        watcher = threading.Thread(target=self._watch_progress, daemon=True)
        watcher.start()
        result: dict | None = None
        try:
            result = self.collect(limit)
            with self._job_lock:
                self._job["result"] = result
        except Exception as exc:  # noqa: BLE001 - ошибка сбора не должна ронять сервер
            with self._job_lock:
                self._job["error"] = str(exc)
        finally:
            with self._job_lock:
                self._job["running"] = False
                self._job["finished_at"] = _utc_now_iso()
                self._job["auto_export"] = None
            try:
                # Сбор закончен — статистика и счётчики выгрузки уже точные:
                # в том числе когда прогон ничего не собрал и вернул прежний.
                self._refresh_stats()
            except Exception:  # noqa: BLE001 - статистика не должна ломать сбор
                pass
            if result is not None:
                # Файл уходит в фоне уже после того, как сбор закрыт: поток
                # сбора не должен ждать сборку и загрузку в Telegram.
                try:
                    auto = self.auto_send_after_collect(result)
                except Exception as exc:  # noqa: BLE001 - автоотправка не роняет сбор
                    auto = {"state": "error", "error": str(exc)}
                with self._job_lock:
                    self._job["auto_export"] = auto

    def _watch_progress(self) -> None:
        """Раз в пару секунд смотрит, сколько уже собрано в базу прогона."""
        while True:
            with self._job_lock:
                if not self._job["running"]:
                    return
            try:
                # Под той же блокировкой, что и сброс базы прогона: иначе
                # чтение может помешать удалению файла в начале сбора.
                with self._db_lock:
                    last = self._last_run_stats()
                # Источник сообщает, сколько людей уже нашёл: пока идёт обход
                # групп, база прогона ещё пуста, а человек видит ноль.
                hint = {}
                source = getattr(self, "_tg_source", None)
                if source is not None:
                    hint = dict(getattr(source, "progress", None) or {})
                with self._job_lock:
                    self._job["progress"] = {
                        "contacts": max(last["contacts"], int(hint.get("contacts", 0) or 0)),
                        "sources": max(last["sources"], int(hint.get("sources", 0) or 0)),
                        "items": max(last["items"], int(hint.get("items", 0) or 0)),
                        "stage": str(hint.get("stage", "") or ""),
                    }
            except Exception:  # noqa: BLE001 - прогресс не должен ломать сбор
                pass
            time.sleep(2)

    def job(self) -> dict:
        """Состояние фонового сбора: идёт/закончен, результат, ошибка."""
        with self._job_lock:
            state = dict(self._job)
        state.setdefault("progress", {})
        return state

    # --- цели -------------------------------------------------------------
    def _load_targets(self) -> None:
        if not TARGETS_FILE.is_file():
            return
        try:
            data = json.loads(TARGETS_FILE.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        for platform in ("tg", "vk"):
            values = data.get(platform) or []
            if isinstance(values, list):
                self._targets[platform] = [str(item).strip() for item in values if str(item).strip()]

    def _save_targets(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        TARGETS_FILE.write_text(
            json.dumps(self._targets, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def _load_excluded(self) -> None:
        """Источники, удалённые пользователем: их данные не попадают в базу."""
        if not EXCLUDED_FILE.is_file():
            return
        try:
            data = json.loads(EXCLUDED_FILE.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        for platform in ("tg", "vk"):
            values = data.get(platform) or []
            if isinstance(values, list):
                self._excluded[platform] = [str(item).strip() for item in values if str(item).strip()]

    def _save_excluded(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        EXCLUDED_FILE.write_text(
            json.dumps(self._excluded, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def targets(self) -> dict[str, list[str]]:
        return {platform: list(values) for platform, values in self._targets.items()}

    def excluded(self) -> dict[str, set[str]]:
        return {platform: set(values) for platform, values in self._excluded.items()}

    def add_targets(self, tg: list[str], vk: list[str]) -> dict[str, list[str]]:
        """Добавляет цели к списку (если такая цель удалена — она снова включается)."""
        for platform, values in (("tg", tg), ("vk", vk)):
            for value in values:
                cleaned = str(value).strip()
                if not cleaned:
                    continue
                if cleaned in self._excluded[platform]:
                    self._excluded[platform].remove(cleaned)
                if cleaned not in self._targets[platform]:
                    self._targets[platform].append(cleaned)
        self._save_excluded()
        self._save_targets()
        return self.targets()

    def set_targets(self, tg: list[str], vk: list[str]) -> dict[str, list[str]]:
        """Полностью заменяет список целей — так работает удаление крестиком."""
        for platform, values in (("tg", tg), ("vk", vk)):
            unique: list[str] = []
            for value in values:
                cleaned = str(value).strip()
                if cleaned and cleaned not in unique:
                    unique.append(cleaned)
            self._targets[platform] = unique
            # Вернувшийся в список источник снова разрешён.
            for cleaned in unique:
                if cleaned in self._excluded[platform]:
                    self._excluded[platform].remove(cleaned)
        self._save_excluded()
        self._save_targets()
        return self.targets()

    def remove_targets(self, tg: list[str], vk: list[str]) -> dict[str, list[str]]:
        """Убирает цели из списка и чистит их данные из баз."""
        removed: list[tuple[str, str]] = []
        for platform, values in (("tg", tg), ("vk", vk)):
            for value in values:
                cleaned = str(value).strip()
                if not cleaned:
                    continue
                if cleaned in self._targets[platform]:
                    self._targets[platform].remove(cleaned)
                if cleaned not in self._excluded[platform]:
                    self._excluded[platform].append(cleaned)
                removed.append((platform, cleaned))
        for platform, value in removed:
            self._purge_source(platform, value)
        self._save_excluded()
        self._save_targets()
        return self.targets()

    def _purge_source(self, platform: str, target: str) -> int:
        """Удаляет данные источника из живой и общей баз."""
        from merge_db import matches_target

        removed = 0
        with self._db_lock:
            for db_path in (LIVE_DB, LAST_RUN_DB, MERGED_DB):
                if not db_path.exists():
                    continue
                removed += _purge_from_db(db_path, platform, target, matches_target)
        return removed

    def clear_targets(self) -> dict[str, list[str]]:
        self._targets = {"tg": [], "vk": []}
        self._save_targets()
        return self.targets()

    # --- источники --------------------------------------------------------
    def _telegram_source(self):
        """MTProto-источник Telegram (иначе — публичное превью)."""
        if self._tg_source is not None:
            return self._tg_source
        from contact_harvester.sources.telegram import (
            TelegramMTProtoSource,
            TelegramWebSource,
        )

        if self.cfg.telegram_mtproto_ready:
            self._tg_source = TelegramMTProtoSource(
                api_id=self.cfg.telegram_api_id or 0,
                api_hash=self.cfg.telegram_api_hash or "",
                phone=self.cfg.telegram_phone,
                session_path=str(self.cfg.telegram_mtproto_session),
                bot_username=self.cfg.telegram_bot_username,
                members=getattr(self.cfg, "telegram_members", True),
                members_scan=getattr(self.cfg, "telegram_members_scan", 20000),
                participants_seconds=getattr(self.cfg, "telegram_participants_seconds", 900),
                reactions_scan=getattr(self.cfg, "telegram_reactions_scan", 2000),
                bios_scan=getattr(self.cfg, "telegram_bios_scan", 0),
                global_search=getattr(self.cfg, "telegram_global_search", True),
                global_search_pages=getattr(self.cfg, "telegram_global_search_pages", 5),
                id_contacts=getattr(self.cfg, "telegram_id_contacts", True),
                related_chats=getattr(self.cfg, "telegram_related_chats", True),
                related_chats_max=getattr(self.cfg, "telegram_related_chats_max", 12),
                related_members=getattr(self.cfg, "telegram_related_members", 1500),
                related_seconds=getattr(self.cfg, "telegram_related_seconds", 600),
                linked_members=getattr(self.cfg, "telegram_linked_members", 5000),
                comment_threads=getattr(self.cfg, "telegram_comment_threads", 400),
                flood_wait_budget=getattr(self.cfg, "telegram_flood_wait_budget", 240),
                max_flood_wait=getattr(self.cfg, "telegram_max_flood_wait", 120),
                linked_groups=getattr(self.cfg, "telegram_linked_groups", 25),
                related_cards=getattr(self.cfg, "telegram_related_cards", 60),
                recommendations=getattr(self.cfg, "telegram_recommendations", 10),
                search_queries=getattr(self.cfg, "telegram_search_queries", 12),
                chat_reactions=getattr(self.cfg, "telegram_chat_reactions", True),
                related_comments=getattr(self.cfg, "telegram_related_comments", 12),
                account_contacts=getattr(self.cfg, "telegram_account_contacts", 0),
                bot_token=getattr(self.cfg, "telegram_bot_token", "") or None,
                excluded_file=str(getattr(self.cfg, "telegram_excluded_file", "") or "") or None,
            )
        else:
            self._tg_source = TelegramWebSource(self._http())
        return self._tg_source

    def _http(self):
        if self._http_client is None:
            from contact_harvester.http_client import HttpClient

            self._http_client = HttpClient(
                user_agent=self.cfg.user_agent,
                rate_limit=self.cfg.rate_limit,
                timeout=self.cfg.timeout,
                max_retries=self.cfg.max_retries,
            )
        return self._http_client

    def _vk(self):
        """Источник VK (нужен access token)."""
        if self._vk_source is None:
            from contact_harvester.sources.vk import VKOfficialSource

            if not self.cfg.vk_token:
                raise RuntimeError("Не задан CH_VK_ACCESS_TOKEN — сбор VK недоступен")
            self._vk_source = VKOfficialSource(self._http(), self.cfg.vk_token)
        return self._vk_source

    # --- сбор -------------------------------------------------------------
    def collect(self, limit: int | None = None) -> dict:
        """Парсит добавленные цели и обновляет общую базу.

        Каждый прогон собирается заново в last_run.db — это результат только
        последнего парсинга, который показывает дашборд. После сбора он
        добавляется в накопительную живую базу и в общую базу выгрузки.
        """
        limit = int(limit or self.default_limit)
        targets = self.targets()
        result: dict = {
            "tg": [],
            "vk": [],
            "items_seen": 0,
            "items_new": 0,
            "contacts_found": 0,
            "hits": 0,
            "errors": [],
            # Пояснения источников: почему участников меньше, чем в счётчике чата.
            "notes": [],
        }
        if not targets["tg"] and not targets["vk"]:
            result["errors"].append("Список целей пуст — добавьте канал/чат или сообщество")
            return result

        DATA_DIR.mkdir(parents=True, exist_ok=True)
        # Прежний прогон сохраняем: если новый ничего не соберёт (все цели
        # недоступны, ошибка входа и т. п.), результат прошлого прогона и
        # файл выгрузки не должны пропасть.
        backup = LAST_RUN_DB.with_name("last_run.prev.db")
        with self._db_lock:
            previous = self._backup_last_run(backup)
            self._reset_last_run()
        storage = Storage(str(LAST_RUN_DB))
        collector = Collector(
            storage,
            default_region=self.cfg.default_region,
            suppressions=load_suppressions(self.cfg.suppress_file),
            min_score=0.0,
            phone_prefixes=self.cfg.phone_prefixes,
            on_progress=lambda message: logging.getLogger("harvest").info(message),
        )
        failure: BaseException | None = None
        try:
            if targets["tg"]:
                source = self._telegram_source()
                if hasattr(source, "notes"):
                    source.notes = []
                stats = collector.collect_many(
                    source, targets["tg"], limit=limit, skip_existing=False
                )
                result["tg"] = targets["tg"]
                result["items_seen"] += stats.items_seen
                result["items_new"] += stats.items_new
                result["contacts_found"] += stats.contacts_found
                result["hits"] += stats.hits
                result["errors"].extend(stats.errors)
                result["notes"].extend(getattr(source, "notes", []) or [])

            if targets["vk"]:
                stats = collector.collect_many(
                    self._vk(), targets["vk"], limit=limit, skip_existing=False
                )
                result["vk"] = targets["vk"]
                result["items_seen"] += stats.items_seen
                result["items_new"] += stats.items_new
                result["contacts_found"] += stats.contacts_found
                result["hits"] += stats.hits
                result["errors"].extend(stats.errors)
            storage.commit()
        except Exception as exc:  # noqa: BLE001 - пронесём дальше, сохранив прежний прогон
            failure = exc
        finally:
            storage.close()

        if failure is not None:
            if previous:
                with self._db_lock:
                    self._restore_last_run(backup)
            self._discard_backup(backup)
            raise failure

        produced = (
            result["items_seen"] > 0 or result["contacts_found"] > 0 or result["hits"] > 0
        )
        if not produced and previous:
            with self._db_lock:
                self._restore_last_run(backup)
            result["kept_previous"] = True
            result["errors"].append(
                "Прогон ничего не собрал — показаны результаты предыдущего парсинга"
            )
        else:
            with self._db_lock:
                self._absorb_last_run()
                result["merged"] = self._merge()
        self._discard_backup(backup)
        result.update(self.status())
        return result

    @staticmethod
    def _db_has_data(path: Path) -> bool:
        """Есть ли в базе прогона хоть что-то собранное."""
        try:
            conn = _read_only(path)
        except sqlite3.Error:
            return False
        try:
            for table in ("contacts", "items"):
                try:
                    count = int(conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
                except sqlite3.Error:
                    continue
                if count > 0:
                    return True
        finally:
            conn.close()
        return False

    def _backup_last_run(self, backup: Path) -> bool:
        """Копия базы прежнего прогона. True — в ней есть данные."""
        if not LAST_RUN_DB.exists() or not self._db_has_data(LAST_RUN_DB):
            return False
        self._discard_backup(backup)
        try:
            source = sqlite3.connect(str(LAST_RUN_DB), timeout=15)
            try:
                target = sqlite3.connect(str(backup), timeout=15)
                try:
                    source.backup(target)
                finally:
                    target.close()
            finally:
                source.close()
        except sqlite3.Error:
            self._discard_backup(backup)
            return False
        return True

    @staticmethod
    def _restore_last_run(backup: Path) -> None:
        """Вернуть базу прежнего прогона на место."""
        for suffix in ("-wal", "-shm"):
            side = LAST_RUN_DB.with_name(LAST_RUN_DB.name + suffix)
            if side.exists():
                try:
                    side.unlink()
                except OSError:
                    pass
        source = sqlite3.connect(str(backup), timeout=15)
        try:
            target = sqlite3.connect(str(LAST_RUN_DB), timeout=15)
            try:
                source.backup(target)
            finally:
                target.close()
        finally:
            source.close()

    @staticmethod
    def _discard_backup(backup: Path) -> None:
        """Убрать временную копию прогона."""
        for suffix in ("", "-wal", "-shm"):
            path = backup.with_name(backup.name + suffix)
            if path.exists():
                try:
                    path.unlink()
                except OSError:
                    pass

    @staticmethod
    def _reset_last_run() -> None:
        """Убирает базу прошлого прогона — результат должен быть свежим.

        Файл может быть занят: его читает поток прогресса. Поэтому сначала
        пробуем удалить, а если не получилось — очищаем таблицы через SQLite.
        """
        for suffix in ("-wal", "-shm"):
            side = LAST_RUN_DB.with_name(LAST_RUN_DB.name + suffix)
            if side.exists():
                try:
                    side.unlink()
                except OSError:
                    pass
        if not LAST_RUN_DB.exists():
            return
        for _ in range(5):
            try:
                LAST_RUN_DB.unlink()
                return
            except OSError:
                time.sleep(0.3)
        try:
            conn = sqlite3.connect(str(LAST_RUN_DB), timeout=15)
            try:
                tables = [
                    row[0] for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                    )
                ]
                for table in tables:
                    conn.execute(f'DELETE FROM "{table}"')
                conn.commit()
            finally:
                conn.close()
        except sqlite3.Error as exc:
            raise RuntimeError(f"не удалось очистить базу прогона: {exc}") from exc

    def _absorb_last_run(self) -> None:
        """Добавляет результат последнего прогона в накопительную живую базу."""
        from merge_db import merge

        if not LAST_RUN_DB.exists():
            return
        temp = LIVE_DB.with_name(LIVE_DB.name + ".merge")
        if temp.exists():
            temp.unlink()
        merge(temp, [path for path in (LIVE_DB, LAST_RUN_DB) if path.exists()], exclude=self.excluded())
        temp.replace(LIVE_DB)

    def _merge(self) -> dict:
        """Сливает собранное с уже готовыми базами в contacts.db."""
        from merge_db import merge

        sources = [path for path in SOURCE_DBS if path.exists()]
        if MERGED_DB.exists():
            MERGED_DB.unlink()
        counts = merge(MERGED_DB, sources, exclude=self.excluded())
        return {
            "sources": counts[0],
            "items": counts[1],
            "contacts": counts[2],
            "links": counts[3],
        }

    # --- фоновая статистика ------------------------------------------------
    def _load_stats_cache(self) -> None:
        """Подхватить последний снимок с диска: дашборд после перезапуска не пуст."""
        try:
            data = json.loads(STATS_CACHE_FILE.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        last = data.get("last") if isinstance(data, dict) else None
        totals = data.get("totals") if isinstance(data, dict) else None
        if not isinstance(last, dict) or not isinstance(totals, dict):
            return
        export = data.get("export") if isinstance(data, dict) else None
        if not isinstance(export, dict):
            export = {"contacts": 0, "sources": 0}
        with self._stats_lock:
            self._stats_snapshot = {
                "last": last,
                "totals": totals,
                "export": export,
                "at": time.monotonic(),
            }
        self._stats_ready.set()
        # Результат последнего прогона с его пояснениями: после перезапуска
        # сервера приложение по-прежнему показывает, почему участников мало.
        result = data.get("result") if isinstance(data, dict) else None
        if isinstance(result, dict) and result:
            with self._job_lock:
                self._job["result"] = result

    def _save_stats_cache(self, snapshot: dict) -> None:
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            job = self.job()
            STATS_CACHE_FILE.write_text(
                json.dumps(
                    {
                        "last": snapshot["last"],
                        "totals": snapshot["totals"],
                        "export": snapshot.get("export") or {"contacts": 0, "sources": 0},
                        "result": job.get("result"),
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
        except OSError:
            pass

    def _refresh_stats(self) -> None:
        """Пересчитать статистику из баз. Зовётся только из фонового потока."""
        if self.job()["running"]:
            return  # базы в работе у потока сбора — не мешаем
        with self._db_lock:
            if self.job()["running"]:
                return
            last = self._last_run_stats()
            totals = self._total_stats()
            export = self._export_counts()
        snapshot = {"last": last, "totals": totals, "export": export, "at": time.monotonic()}
        with self._stats_lock:
            self._stats_snapshot = snapshot
        self._stats_ready.set()
        self._save_stats_cache(snapshot)

    def _stats_worker(self) -> None:
        while True:
            try:
                self._refresh_stats()
            except Exception:  # noqa: BLE001 - статистика не должна ронять сервер
                pass
            time.sleep(STATS_REFRESH_SECONDS)

    def _ensure_stats_worker(self) -> None:
        thread = self._stats_thread
        if thread is not None and thread.is_alive():
            return
        thread = threading.Thread(target=self._stats_worker, name="stats", daemon=True)
        self._stats_thread = thread
        thread.start()

    def _stats(self) -> tuple[dict, dict]:
        """Последний готовый снимок статистики — в запросе базы не читаются.

        Фоновый поток запускается при создании сервиса и сам обновляет снимок;
        запрос только берёт готовое.
        """
        with self._stats_lock:
            snapshot = self._stats_snapshot
        if snapshot is None:
            # Первый запрос сразу после запуска: ждём, пока поток посчитает.
            self._stats_ready.wait(STATS_FIRST_WAIT_SECONDS)
            with self._stats_lock:
                snapshot = self._stats_snapshot
        if snapshot is None:
            return dict(_EMPTY_LAST_RUN), dict(_EMPTY_TOTALS)
        return dict(snapshot["last"]), dict(snapshot["totals"])

    def _export_snapshot(self) -> dict:
        """Сколько контактов в файле выгрузки — из снимка, базы не читаем."""
        with self._stats_lock:
            snapshot = self._stats_snapshot
        if snapshot is None:
            self._stats_ready.wait(STATS_FIRST_WAIT_SECONDS)
            with self._stats_lock:
                snapshot = self._stats_snapshot
        export = (snapshot or {}).get("export")
        if not isinstance(export, dict):
            return {"contacts": 0, "sources": 0, "links": 0}
        return {
            "contacts": int(export.get("contacts") or 0),
            "sources": int(export.get("sources") or 0),
            "links": int(export.get("links") or 0),
        }

    # --- статистика -------------------------------------------------------
    def _last_run_stats(self) -> dict:
        """Статистика только последнего парсинга (база last_run.db)."""
        empty = {
            "contacts": 0,
            "sources": 0,
            "items": 0,
            "links": 0,
            "by_platform": [],
            "top_chats": [],
            "coverage": [],
            "at": "",
        }
        if not LAST_RUN_DB.exists():
            return empty
        try:
            conn = _read_only(LAST_RUN_DB)
            try:
                stats = _counts(conn)
                sources = conn.execute("SELECT COUNT(*) FROM sources").fetchone()[0]
                by_platform = [
                    {"platform": row["platform"], "count": row["n"]}
                    for row in conn.execute(
                        "SELECT platform, COUNT(*) AS n FROM sources GROUP BY platform ORDER BY n DESC"
                    )
                ]
                top_chats = [
                    {"title": row["title"], "key": row["key"], "count": row["n"]}
                    for row in conn.execute(
                        """
                        SELECT COALESCE(NULLIF(s.title, ''), s.key) AS title, s.key,
                               COUNT(ci.id) AS n
                          FROM contact_items ci
                          JOIN items   i ON i.id = ci.item_id
                          JOIN sources s ON s.uid = i.source_uid
                         GROUP BY s.uid
                         ORDER BY n DESC
                         LIMIT 12
                        """
                    )
                ]
                at = conn.execute(
                    "SELECT MAX(created_at) AS at FROM items"
                ).fetchone()["at"] or ""
                coverage = coverage_rows(conn)
            finally:
                conn.close()
        except Exception:  # noqa: BLE001 - статистика не должна ломать сервер
            return empty
        return {
            "contacts": int(stats.get("contacts", 0)),
            "sources": int(sources),
            "items": int(stats.get("items", 0)),
            "links": int(stats.get("links", 0)),
            "by_platform": by_platform,
            "top_chats": top_chats,
            "coverage": coverage,
            "at": at,
        }

    def _cached_totals(self) -> dict:
        """Накопленные цифры из кэша — базу не трогаем (идёт сбор)."""
        cached = self._totals_cache
        if cached:
            return dict(cached[2])
        return {"contacts": 0, "sources": 0, "items": 0, "links": 0}

    def _total_stats(self) -> dict:
        """Накопленные данные общей базы (для выгрузки).

        Приложение опрашивает статус каждые 2,5 секунды, а общая база бывает
        большой (десятки мегабайт) — поэтому цифры кэшируются на несколько
        секунд и пересчитываются, только когда база изменилась.
        """
        totals = {"contacts": 0, "sources": 0, "items": 0, "links": 0}
        if not MERGED_DB.exists():
            return totals
        stamp = self._export_cache_key()
        now = time.monotonic()
        cached = self._totals_cache
        if cached and cached[0] == stamp and now - cached[1] < 5.0:
            return dict(cached[2])
        try:
            conn = _read_only(MERGED_DB)
            try:
                stats = _counts(conn)
                sources = conn.execute("SELECT COUNT(*) FROM sources").fetchone()[0]
            finally:
                conn.close()
        except Exception:  # noqa: BLE001 - статистика не должна ломать сервер
            # Базу прямо сейчас переписывает слияние — отдаём последние цифры.
            return self._cached_totals()
        totals["contacts"] = int(stats.get("contacts", 0))
        totals["sources"] = int(sources)
        totals["items"] = int(stats.get("items", 0))
        totals["links"] = int(stats.get("links", 0))
        self._totals_cache = (stamp, now, dict(totals))
        return totals

    # --- выгрузка ---------------------------------------------------------
    def _export_cache_key(self) -> float:
        """Метка базы: изменилась — пересобираем выгрузку."""
        try:
            return MERGED_DB.stat().st_mtime
        except OSError:
            return 0.0

    def _export_stamp(self) -> float:
        """Метка базы последнего прогона — по ней кэшируется файл выгрузки."""
        try:
            return LAST_RUN_DB.stat().st_mtime
        except OSError:
            return 0.0

    def _cached_export(self, kind: str, builder) -> bytes:
        """Готовый файл переиспользуем, пока база прогона не менялась."""
        stamp = self._export_stamp()
        cached = self._exports.get(kind)
        if cached and cached[0] == stamp:
            return cached[1]
        payload = builder()
        self._exports[kind] = (stamp, payload)
        return payload

    def _load_export_rows(self) -> tuple[list[dict], list[dict], list[dict], list[dict]]:
        """Контакты и найденные места последнего парсинга.

        В выгрузку попадает только последний прогон (data/last_run.db), а не
        вся накопленная база. Сайты и ссылки на YouTube идут отдельным листом
        и помечаются в CSV — иначе файл канала-рассылки почти пустой.
        """
        if not LAST_RUN_DB.exists():
            return [], [], [], []
        include_links = bool(getattr(self.cfg, "export_include_links", True))
        with self._db_lock:
            with Storage(str(LAST_RUN_DB)) as storage:
                found = list(storage.list_contacts())
                contacts = [row for row in found if _keep_in_export(row)]
                links = [row for row in found if _is_link_row(row)] if include_links else []
                kinds = sorted({str(row.get("kind") or "") for row in found})
                places = list(storage.list_hits(kinds=kinds)) if kinds else []
                hits = [row for row in places if _keep_in_export(row)]
                link_hits = [row for row in places if _is_link_row(row)] if include_links else []
        return contacts, hits, links, link_hits

    def _export_counts(self) -> dict:
        """Сколько контактов попадёт в файл выгрузки (последний прогон)."""
        empty = {"contacts": 0, "sources": 0}
        if not LAST_RUN_DB.exists():
            return empty
        try:
            conn = _read_only(LAST_RUN_DB)
            try:
                rows = conn.execute(
                    "SELECT kind, normalized, value, display FROM contacts"
                ).fetchall()
                sources = int(conn.execute("SELECT COUNT(*) FROM sources").fetchone()[0])
            finally:
                conn.close()
        except Exception:  # noqa: BLE001 - статистика не должна ломать сервер
            return empty
        kept = [dict(row) for row in rows if _keep_in_export(dict(row))]
        links = [dict(row) for row in rows if _is_link_row(dict(row))]
        return {"contacts": len(kept) + len(links), "sources": sources, "links": len(links)}

    @staticmethod
    def _split_by_kind(contacts: list[dict]) -> list[tuple[str, list[dict]]]:
        """Разложить контакты по вкладкам книги: (название листа, строки)."""
        grouped: dict[str, list[dict]] = {}
        for row in contacts:
            grouped.setdefault(str(row.get("kind") or ""), []).append(row)
        sheets: list[tuple[str, list[dict]]] = []
        for title, kind in EXPORT_SHEETS:
            rows = grouped.pop(kind, [])
            # Первые три вкладки — всегда, остальные — только когда есть строки.
            if rows or kind in ALWAYS_EXPORT_KINDS:
                sheets.append((title, rows))
        other = [row for rows in grouped.values() for row in rows]
        if other:
            sheets.append(("Прочие", other))
        return sheets

    def csv_bytes(self) -> bytes:
        """CSV с контактами последнего парсинга (все колонки выгрузки)."""
        return self._cached_export("csv", self._build_csv)

    def _build_csv(self) -> bytes:
        contacts, _hits, links, _link_hits = self._load_export_rows()
        buffer = io.StringIO()
        fields = list(CONTACT_FIELDS) + ["section"]
        writer = csv.DictWriter(buffer, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for row in contacts:
            writer.writerow(
                {**{field: row.get(field, "") for field in CONTACT_FIELDS}, "section": "contact"}
            )
        for row in links:
            writer.writerow(
                {**{field: row.get(field, "") for field in CONTACT_FIELDS}, "section": "link"}
            )
        return ("\ufeff" + buffer.getvalue()).encode("utf-8")

    @staticmethod
    def _empty_csv() -> bytes:
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=CONTACT_FIELDS)
        writer.writeheader()
        return ("\ufeff" + buffer.getvalue()).encode("utf-8")

    def xlsx_bytes(self) -> bytes:
        """Excel-книга с листами по видам контактов."""
        return self._cached_export("xlsx", self._build_xlsx)

    def _build_xlsx(self) -> bytes:
        """Книга: телефоны, Telegram ID, VK и остальные виды контактов."""
        import tempfile

        from contact_harvester import exporters

        contacts, hits, links, link_hits = self._load_export_rows()
        sheets = self._split_by_kind(contacts)
        if links:
            # Сайты и видео с YouTube — отдельным листом: в канале-рассылке
            # почти все находки именно такие.
            sheets.append(("Сайты и ссылки", links))

        handle = tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False)
        handle.close()
        temp_path = Path(handle.name)
        try:
            exporters.export_xlsx_sheets(temp_path, sheets, list(hits) + list(link_hits))
            return temp_path.read_bytes()
        finally:
            temp_path.unlink(missing_ok=True)

    # --- автоотправка после парсинга ---------------------------------------
    def _load_auto_export(self) -> dict:
        """Настройки автоотправки: файл + переменные окружения.

        CH_AUTO_EXPORT         — on/off (по умолчанию on);
        CH_AUTO_EXPORT_KIND    — csv | xlsx | both (по умолчанию csv);
        CH_AUTO_EXPORT_CHAT_ID — получатель, если он ещё не известен.
        """
        settings: dict = {"enabled": True, "chat_id": None, "kind": "csv"}
        if AUTO_EXPORT_FILE.is_file():
            try:
                saved = json.loads(AUTO_EXPORT_FILE.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                saved = {}
            if isinstance(saved, dict):
                chat_id = saved.get("chat_id")
                if isinstance(chat_id, int) and not isinstance(chat_id, bool):
                    settings["chat_id"] = chat_id
                kind = str(saved.get("kind") or "").lower()
                if kind in ("csv", "xlsx", "both"):
                    settings["kind"] = kind
                if "enabled" in saved:
                    settings["enabled"] = bool(saved["enabled"])

        mode = (os.environ.get("CH_AUTO_EXPORT") or "").strip().lower()
        if mode in ("off", "0", "no", "false", "нет"):
            settings["enabled"] = False
        elif mode in ("on", "1", "yes", "true", "да"):
            settings["enabled"] = True
        kind = (os.environ.get("CH_AUTO_EXPORT_KIND") or "").strip().lower()
        if kind in ("csv", "xlsx", "both"):
            settings["kind"] = kind
        chat = (os.environ.get("CH_AUTO_EXPORT_CHAT_ID") or "").strip()
        if chat:
            try:
                settings["chat_id"] = int(chat)
            except ValueError:
                pass
        return settings

    def _save_auto_export(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        AUTO_EXPORT_FILE.write_text(
            json.dumps(self._auto_export, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def _remember_recipient(self, chat_id: int, kind: str) -> None:
        """Запомнить получателя: ему файл придёт и после следующего парсинга."""
        changed = False
        if self._auto_export.get("chat_id") != int(chat_id):
            self._auto_export["chat_id"] = int(chat_id)
            changed = True
        # Формат из окружения не перетираем — его задал администратор.
        if not (os.environ.get("CH_AUTO_EXPORT_KIND") or "").strip() and kind in ("csv", "xlsx"):
            if self._auto_export.get("kind") != kind:
                self._auto_export["kind"] = kind
                changed = True
        if changed:
            try:
                self._save_auto_export()
            except OSError:
                pass

    def _auto_export_kinds(self) -> list[str]:
        kind = str(self._auto_export.get("kind") or "csv").lower()
        if kind == "both":
            return ["csv", "xlsx"]
        return ["xlsx" if kind == "xlsx" else "csv"]

    def _discover_recipient_from_bot_buffer(self) -> int | None:
        """Найти личный чат с ботом в буфере обновлений парсера.

        Bot API не отдаёт список тех, кто писал боту, а `getUpdates` читает сам
        парсер — поэтому смотрим его файл состояния и берём последний личный
        чат. Файл только читаем, ничего не подтверждаем и не удаляем.
        """
        path = getattr(self.cfg, "telegram_bot_state", None)
        if not path:
            return None
        try:
            state = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, TypeError, json.JSONDecodeError):
            return None
        if not isinstance(state, dict):
            return None
        best_id: int | None = None
        best_update = -1
        for update in state.get("pending") or []:
            if not isinstance(update, dict):
                continue
            for key in ("message", "edited_message"):
                payload = update.get(key)
                if not isinstance(payload, dict):
                    continue
                chat = payload.get("chat")
                if not isinstance(chat, dict) or chat.get("type") != "private":
                    continue
                chat_id = chat.get("id")
                if not isinstance(chat_id, int) or isinstance(chat_id, bool):
                    continue
                update_id = int(update.get("update_id") or 0)
                if update_id >= best_update:
                    best_update = update_id
                    best_id = chat_id
        return best_id

    def auto_export_info(self) -> dict:
        """Что видно приложению: включено ли и знаем ли мы получателя."""
        return {
            "enabled": bool(self._auto_export.get("enabled")),
            "kind": str(self._auto_export.get("kind") or "csv"),
            "recipient": self._auto_export.get("chat_id") is not None,
        }

    def auto_send_after_collect(self, result: dict) -> dict:
        """После завершённого парсинга — прислать выгрузку в Telegram.

        Отправляем в фоне: сборка файла и загрузка занимают десятки секунд, а
        поток сбора уже завершился и ждать не должен. Возвращаем только отчёт о
        том, что запущено.
        """
        if not self._auto_export.get("enabled"):
            return {"state": "off", "note": "автоотправка выключена (CH_AUTO_EXPORT=off)"}
        if not result.get("tg") and not result.get("vk"):
            return {"state": "skipped", "note": "список целей пуст — парсинг не запускался"}
        found = int(result.get("contacts_found") or 0)
        seen = int(result.get("items_seen") or 0)
        if found <= 0 and seen <= 0:
            return {"state": "skipped", "note": "прогон ничего не собрал — файл не отправляю"}
        if result.get("kept_previous"):
            return {"state": "skipped", "note": "показан прежний прогон — файл не отправляю"}
        if LAST_RUN_DB.exists():
            try:
                counts = self._export_counts()
            except Exception:  # noqa: BLE001 - не смогли посчитать, лучше не слать
                counts = {"contacts": 0}
            if int(counts.get("contacts") or 0) <= 0:
                return {"state": "skipped", "note": "в выгрузке нет контактов — файл не отправляю"}
        token = (self.cfg.telegram_bot_token or "").strip()
        if not token:
            return {"state": "error", "error": "не задан токен бота (CH_TELEGRAM_BOT_TOKEN)"}
        chat_id = self._auto_export.get("chat_id")
        if chat_id is None:
            # Бот не может написать человеку, который ни разу не нажимал Start.
            # Как только диалог появится, его видно в буфере обновлений.
            found = self._discover_recipient_from_bot_buffer()
            if found is not None:
                self._remember_recipient(found, "csv")
                chat_id = found
        if chat_id is None:
            return {
                "state": "skipped",
                "note": "неизвестен получатель — откройте бота и нажмите Start, "
                        "либо задайте CH_AUTO_EXPORT_CHAT_ID",
            }
        found = int(result.get("contacts_found") or 0)
        prefix = f"Парсинг завершён: найдено контактов — {found}. "
        files: list[str] = []
        for extension in self._auto_export_kinds():
            with self._send_lock:
                if (int(chat_id), extension) in self._sending:
                    continue
                self._sending.add((int(chat_id), extension))
            threading.Thread(
                target=self._send_export_job,
                args=(token, int(chat_id), extension),
                kwargs={"prefix": prefix},
                daemon=True,
            ).start()
            files.append(f"contacts.{extension}")
        if not files:
            return {"state": "skipped", "note": "выгрузка уже отправляется"}
        return {"state": "sending", "files": files, "chat_id": int(chat_id)}

    def send_export_to_telegram(self, kind: str, init_data: str) -> dict:
        """Отправить выгрузку в чат с ботом — на телефон, где нажали кнопку.

        Кто нажал кнопку, тому бот и присылает файл: пользователь определяется
        по подписи Telegram.WebApp.initData, которую нельзя подделать без токена
        бота. Так файл приходит на то устройство, где открыто приложение, даже
        если WebView не умеет скачивать файлы.

        Отвечаем сразу: подпись и «может ли бот написать этому человеку»
        проверяются за секунду, а сборка файла и загрузка в Telegram уходят в
        фон — через туннель ответ дольше ~100 секунд обрывается, а большой файл
        (Excel на несколько мегабайт) загружается дольше.
        """
        token = (self.cfg.telegram_bot_token or "").strip()
        if not token:
            return {"ok": False, "error": "на сервере не задан токен бота (CH_TELEGRAM_BOT_TOKEN)"}
        try:
            user = verify_init_data(init_data, token)
        except (ValueError, json.JSONDecodeError) as exc:
            return {"ok": False, "error": f"не удалось подтвердить пользователя Telegram ({exc})"}
        chat_id = int(user["id"])
        extension = "xlsx" if str(kind).lower() == "xlsx" else "csv"
        filename = f"contacts.{extension}"
        try:
            get_chat(token, chat_id)
        except (RuntimeError, urllib.error.URLError, OSError, ValueError) as exc:
            message = str(exc)
            if "chat not found" in message or "initiate conversation" in message:
                message = "нет диалога с ботом — откройте бота и нажмите Start"
            elif "blocked" in message:
                message = "бот заблокирован — разблокируйте его в диалоге"
            return {"ok": False, "error": f"Telegram: {message}"}
        # Человек получил файл кнопкой — запоминаем его: после следующего
        # парсинга выгрузка придёт ему сама.
        self._remember_recipient(chat_id, extension)
        with self._send_lock:
            if (chat_id, extension) in self._sending:
                return {
                    "ok": True,
                    "sending": True,
                    "file": filename,
                    "sent_to": chat_id,
                    "note": "файл уже отправляется",
                }
            self._sending.add((chat_id, extension))
        threading.Thread(
            target=self._send_export_job, args=(token, chat_id, extension), daemon=True
        ).start()
        return {"ok": True, "sending": True, "file": filename, "sent_to": chat_id}

    def _send_export_job(self, token: str, chat_id: int, extension: str, prefix: str = "") -> None:
        """Собрать файл и загрузить его в Telegram (в фоне)."""
        try:
            if prefix:
                # Автоотправка сразу после парсинга: снимок статистики мог
                # отстать на пару секунд — пересчитываем, чтобы в подписи были
                # свежие цифры.
                try:
                    self._refresh_stats()
                except Exception:  # noqa: BLE001 - подпись не должна ломать отправку
                    pass
            payload = self.xlsx_bytes() if extension == "xlsx" else self.csv_bytes()
            last = self._stats()[0]
            caption = prefix + (
                f"Последний парсинг: {last.get('contacts', 0)} контактов "
                f"из {last.get('sources', 0)} источников"
            )
            send_document(token, chat_id, f"contacts.{extension}", payload, caption)
            print(
                f"выгрузка {extension} отправлена в чат {chat_id} ({len(payload)} байт)", flush=True
            )
        except Exception as exc:  # noqa: BLE001 - фоновая задача не должна ронять сервер
            print(f"не удалось отправить выгрузку {extension} в чат {chat_id}: {exc}", flush=True)
        finally:
            with self._send_lock:
                self._sending.discard((chat_id, extension))

    def status(self) -> dict:
        """Состояние сервера.

        contacts/sources/items/links — результат последнего парсинга (его же
        показывает дашборд), totals — накопленные данные общей базы (выгрузка).

        Базы в запросе не читаются: цифры приходят из снимка, который считает
        фоновый поток. Раньше каждый опрос читал общую базу (десятки мегабайт)
        — на загруженной машине ответ занимал до полуминуты, и телефон
        показывал «Failed to fetch». Пока идёт сбор, показываем живой прогресс
        из базы прогона.
        """
        job = self.job()
        last, totals = self._stats()
        if job["running"]:
            progress = job.get("progress") or {}
            last = {
                "contacts": progress.get("contacts", 0),
                "sources": progress.get("sources", 0),
                "items": progress.get("items", 0),
                "links": 0,
                "by_platform": [],
                "top_chats": [],
                "at": "",
            }
        return {
            "ok": True,
            "app_version": APP_VERSION,
            "contacts": last["contacts"],
            "sources": last["sources"],
            "items": last["items"],
            "links": last["links"],
            "last_run": last,
            "totals": totals,
            "targets": self.targets(),
            "collect": job,
            "auto_export": self.auto_export_info(),
            # Сколько контактов реально попадёт в файл выгрузки: последний
            # прогон (контакты + найденные ссылки, если они не отключены).
            "export": self._export_snapshot(),
            "phone_prefixes": self.cfg.phone_prefixes,
            "tunnel": self.tunnel_url(),
            "ngrok_tunnel": self.ngrok_tunnel(),
            "backends": {
                "telegram_mtproto": self.cfg.telegram_mtproto_ready,
                "vk": bool(self.cfg.vk_token),
            },
        }

    def ngrok_tunnel(self) -> str:
        """Адрес второго канала (ngrok) — на случай, если serveo погаснет."""
        if not NGROK_URL_FILE.exists():
            return ""
        try:
            text = NGROK_URL_FILE.read_text(encoding="utf-8-sig").strip()
        except OSError:
            return ""
        return text if TUNNEL_URL_OK.match(text) else ""

    def tunnel_url(self) -> str:
        """Публичный https-адрес (туннель cloudflared), если он запущен.

        Файл адреса иногда остаётся с BOM или с мусором — такой адрес телефон
        использовать не сможет, поэтому отсекаем всё, что не похоже на ссылку.
        """
        if not TUNNEL_FILE.exists():
            return ""
        try:
            text = TUNNEL_FILE.read_text(encoding="utf-8-sig").strip()
        except OSError:
            return ""
        return text if TUNNEL_URL_OK.match(text) else ""


class Handler(BaseHTTPRequestHandler):
    service: Service
    token: str = ""
    server_version = "ContactHarvester/0.1"
    protocol_version = "HTTP/1.1"
    # Соединение не должно держать поток вечно: оборванный туннель или закрытый
    # WebView на телефоне оставляют сокет «висеть», и без таймаута поток
    # блокируется навсегда.
    timeout = 30

    # --- вспомогательное --------------------------------------------------
    def log_message(self, fmt: str, *args) -> None:  # noqa: A003 - формат BaseHTTPRequestHandler
        # Ключ в адресе (token=…) не должен попасть в лог.
        line = re.sub(r"token=[^&\s\"]+", "token=***", fmt % args)
        print(f"[{self.log_date_time_string()}] {line}", flush=True)

    def _authorized(self) -> bool:
        """Доступ к API — только по ключу Mini App (заголовок X-Token)."""
        provided = (self.headers.get("X-Token") or "").strip()
        if not provided:
            query = parse_qs(urlparse(self.path).query)
            provided = (query.get("token") or [""])[0].strip()
        expected = (Handler.token or "").strip()
        if not expected:
            return True
        return secrets.compare_digest(provided, expected)

    def _deny(self) -> None:
        self._json({"ok": False, "error": "нужен ключ доступа (X-Token)"}, code=401)

    def _send(
        self,
        code: int,
        body: bytes,
        content_type: str,
        extra: dict | None = None,
        close: bool = False,
    ) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Token")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Cache-Control", "no-store")
        if close:
            # Туннель serveo переписывает ответ в chunked и ждёт конца соединения,
            # чтобы дописать последний чанк. Постоянное соединение держит его
            # до таймаута — страница доходит до телефона через минуту вместо
            # долей секунды. Для статики соединение закрываем сразу.
            self.send_header("Connection", "close")
            self.close_connection = True
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, payload: dict, code: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(code, body, "application/json; charset=utf-8")

    def _start_collect(self, raw_limit) -> None:
        """Запустить фоновый сбор и сразу ответить.

        Сбор идёт в отдельном потоке: через туннель запрос дольше ~100 секунд
        рвётся, поэтому приложение запускает сбор и следит за ним через
        /api/status. Ответ отдаём сразу и пишем в журнал — так видно, что
        запрос с телефона дошёл, даже если связь оборвалась следом.
        """
        try:
            limit = int(raw_limit) if raw_limit else None
        except (TypeError, ValueError):
            limit = None
        self.log_message(
            "запуск сбора: limit=%s, клиент %s",
            limit if limit else "по умолчанию",
            self.client_address[0] if self.client_address else "?",
        )
        answer = self.service.start_collect(limit)
        self._json(answer, code=200 if answer.get("ok") else 409)

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {}

    def _send_export(self, payload: dict) -> None:
        """Бот присылает выгрузку в чат — на телефон, где нажали кнопку.

        Отвечаем всегда 200: в теле ответа есть понятная причина отказа, и
        приложение показывает её пользователю.
        """
        kind = str(payload.get("kind") or "csv").lower()
        init_data = str(payload.get("init_data") or "")
        self.log_message("запрос выгрузки в Telegram: формат %s", "xlsx" if kind == "xlsx" else "csv")
        if not init_data:
            self._json({"ok": False, "error": "нет данных Telegram — откройте приложение из бота"})
            return
        self._json(self.service.send_export_to_telegram(kind, init_data))

    # --- маршруты ---------------------------------------------------------
    def do_OPTIONS(self) -> None:  # noqa: N802 - имя метода задано базовым классом
        self._send(204, b"", "text/plain")
    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path.startswith("/api/"):
            if not self._authorized():
                self._deny()
                return
        if path == "/api/ping":
            # Лёгкая проверка живости: ни баз, ни блокировок — её дёргает
            # супервизор, чтобы понять, что сервер не завис.
            self._json({"ok": True, "app_version": APP_VERSION})
            return
        if path == "/api/status":
            # Статус только читает данные и не берёт общую блокировку: пока
            # идёт сбор, приложение опрашивает его каждые 2,5 секунды, и ответ
            # не должен ждать ни выгрузку, ни чужое чтение базы.
            self._json(self.service.status())
            return
        if path == "/api/collect":
            # Запасной путь запуска: обычный GET без заголовков. Браузер не
            # делает предварительный OPTIONS-запрос, поэтому запуск проходит
            # даже там, где POST с заголовком X-Token блокируется сетью.
            if self.command == "HEAD":
                # Проверка доступности маршрута — ничего не запускаем.
                self._send(200, b"", "application/json; charset=utf-8")
                return
            query = parse_qs(urlparse(self.path).query)
            self._start_collect((query.get("limit") or [""])[0])
            return
        if path == "/api/contacts.csv":
            if self.command == "HEAD":
                # Проверка перед скачиванием: файл не собираем, только заголовки.
                self._send(
                    200, b"", "text/csv; charset=utf-8",
                    {"Content-Disposition": 'attachment; filename="contacts.csv"'},
                )
                return
            with self.service.lock:
                payload = self.service.csv_bytes()
            self._send(
                200,
                payload,
                "text/csv; charset=utf-8",
                {"Content-Disposition": 'attachment; filename="contacts.csv"'},
            )
            return
        if path == "/api/contacts.xlsx":
            if self.command == "HEAD":
                # Проверка перед скачиванием: книгу не собираем, только заголовки.
                self._send(
                    200, b"",
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    {"Content-Disposition": 'attachment; filename="contacts.xlsx"'},
                )
                return
            with self.service.lock:
                payload = self.service.xlsx_bytes()
            self._send(
                200,
                payload,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                {"Content-Disposition": 'attachment; filename="contacts.xlsx"'},
            )
            return
        self._serve_static(path)

    def do_HEAD(self) -> None:  # noqa: N802 - имя метода задано базовым классом
        """То же, что GET, но без тела: приложение проверяет файл перед скачиванием."""
        self.do_GET()

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path.startswith("/api/"):
            if not self._authorized():
                self._deny()
                return
        payload = self._body()
        if path == "/api/targets":
            with self.service.lock:
                removed = payload.get("removed") or {}
                tg = [str(item) for item in (payload.get("tg") or [])]
                vk = [str(item) for item in (payload.get("vk") or [])]
                if payload.get("replace"):
                    # Приложение присылает полный список: так работает удаление.
                    targets = self.service.set_targets(tg, vk)
                    removed_tg = [str(item) for item in (removed.get("tg") or [])]
                    removed_vk = [str(item) for item in (removed.get("vk") or [])]
                    if removed_tg or removed_vk:
                        targets = self.service.remove_targets(removed_tg, removed_vk)
                else:
                    targets = self.service.add_targets(tg, vk)
            self._json({"ok": True, "targets": targets})
            return
        if path == "/api/clear":
            with self.service.lock:
                targets = self.service.clear_targets()
            self._json({"ok": True, "targets": targets})
            return
        if path == "/api/collect":
            self._start_collect(payload.get("limit"))
            return
        if path == "/api/export/send":
            self._send_export(payload)
            return
        self._json({"ok": False, "error": "неизвестный маршрут"}, code=404)

    def do_DELETE(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path.startswith("/api/"):
            if not self._authorized():
                self._deny()
                return
        if path == "/api/targets":
            with self.service.lock:
                targets = self.service.clear_targets()
            self._json({"ok": True, "targets": targets})
            return
        self._json({"ok": False, "error": "неизвестный маршрут"}, code=404)

    def _serve_static(self, path: str) -> None:
        if path in ("/", ""):
            path = "/index.html"
        target = (WEB_DIR / path.lstrip("/")).resolve()
        try:
            target.relative_to(WEB_DIR.resolve())
        except ValueError:
            self._json({"ok": False, "error": "путь за пределами каталога"}, code=403)
            return
        if not target.is_file():
            self._json({"ok": False, "error": "не найдено"}, code=404)
            return
        content_type = CONTENT_TYPES.get(target.suffix, "application/octet-stream")
        body = target.read_bytes()
        # Страница приложения весит около 60 КБ, а бесплатный туннель отдаёт
        # её десятки секунд и нередко обрывает на середине. Сжатый ответ
        # браузер распаковывает сам, поэтому телефон получает страницу целиком.
        #
        # Сжатие включаем всегда, даже если клиент его не просил: бесплатный
        # туннель serveo обрывает ответ примерно на 22 КБ, и без сжатия
        # страница до телефона не доходит. Все браузеры и Telegram WebView
        # понимают gzip — ответ сжат и помечен заголовком Content-Encoding.
        compressed = gzip.compress(body, compresslevel=6)
        if len(compressed) < len(body):
            self._send(
                200,
                compressed,
                content_type,
                {"Content-Encoding": "gzip", "Vary": "Accept-Encoding"},
                close=True,
            )
            return
        self._send(200, body, content_type, close=True)


class QuietServer(ThreadingHTTPServer):
    """Сервер, который не шумит в лог из-за разрыва соединений браузера."""

    daemon_threads = True
    # Телефон и туннель открывают сразу несколько соединений — маленькая
    # очередь по умолчанию (5) заставляла бы их ждать или отваливаться.
    request_queue_size = 128

    def handle_error(self, request, client_address) -> None:
        error = sys.exc_info()[1]
        if isinstance(error, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError)):
            return
        super().handle_error(request, client_address)


VIRTUAL_ADAPTER = re.compile(
    r"(vEthernet|WSL|Hyper-V|Loopback|Teredo|TAP-|Tunnel|VPN|virbr|docker|tun\d|wg\d|zerotier)",
    re.IGNORECASE,
)


_LAN_IPS: list[str] | None = None


def lan_ips() -> list[str]:
    """IPv4-адреса компьютера в обычных сетях (без VPN, WSL и виртуальных адаптеров).

    Список считается один раз: на загруженной машине запуск PowerShell может
    занять десятки секунд, а адреса за время работы сервера не меняются.
    """
    global _LAN_IPS
    if _LAN_IPS is None:
        _LAN_IPS = _discover_lan_ips()
    return list(_LAN_IPS)


def _discover_lan_ips() -> list[str]:
    found: list[str] = []
    if sys.platform == "win32":
        command = (
            "Get-NetIPAddress -AddressFamily IPv4 | "
            "Select-Object IPAddress,InterfaceAlias | ConvertTo-Json -Compress"
        )
        try:
            raw = subprocess.run(
                ["powershell", "-NoProfile", "-Command", command],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
            ).stdout
            rows = json.loads(raw) if raw.strip() else []
            if isinstance(rows, dict):
                rows = [rows]
            for row in rows:
                address = str(row.get("IPAddress") or "")
                alias = str(row.get("InterfaceAlias") or "")
                if address.startswith(("127.", "169.254.")) or not address:
                    continue
                if VIRTUAL_ADAPTER.search(alias):
                    continue
                if address not in found:
                    found.append(address)
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
            found = []
    if not found:
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                address = str(info[4][0])
                if address.startswith(("127.", "169.254.")):
                    continue
                if address not in found:
                    found.append(address)
        except OSError:
            found = []
    return found


def local_ip() -> str:
    """IP компьютера в локальной сети — его нужно указать в приложении с телефона."""
    candidates = lan_ips()
    # Приоритет у домашних сетей: 192.168.x.x и 10.x.x.x.
    for address in candidates:
        if address.startswith(("192.168.", "10.")):
            return address
    if candidates:
        return candidates[0]
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("8.8.8.8", 80))
        return probe.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        probe.close()


def load_miniapp_key() -> str:
    """Ключ доступа к серверу сбора.

    Тот же ключ, что шифрует снимок в Mini App: приложение передаёт его
    заголовком X-Token, поэтому посторонний сайт не достанет контакты.
    """
    value = (os.environ.get("CH_MINIAPP_KEY") or "").strip()
    if not value and MINIAPP_KEY_FILE.exists():
        value = MINIAPP_KEY_FILE.read_text(encoding="utf-8").strip()
    if not value:
        value = secrets.token_urlsafe(16)
        MINIAPP_KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
        MINIAPP_KEY_FILE.write_text(value + "\n", encoding="utf-8")
        print("Ключ сгенерирован и сохранён в data/miniapp_key.txt")
    return value


def main() -> int:
    parser = argparse.ArgumentParser(description="Сервер Mini App со сбором контактов")
    parser.add_argument("--host", default="127.0.0.1", help="адрес прослушивания")
    parser.add_argument("--port", type=int, default=8899, help="порт")
    parser.add_argument("--limit", type=int, default=300, help="сообщений на источник")
    args = parser.parse_args()

    load_dotenv(ROOT / ".env")
    cfg = load_config()
    service = Service(cfg, limit=args.limit)
    Handler.service = service
    key = load_miniapp_key()
    Handler.token = key

    server = QuietServer((args.host, args.port), Handler)
    # Принимать запросы начинаем сразу, а баннер печатаем уже после: список
    # адресов в сети считается через PowerShell и на загруженной машине может
    # занять минуты — телефон не должен всё это время ждать ответа.
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"Mini App: http://{args.host}:{args.port}/?key={key}")
    if args.host == "127.0.0.1":
        print("Доступ только с этого компьютера. Для телефона: "
              "python scripts/serve_miniapp.py --host 0.0.0.0")
    else:
        addresses = lan_ips()
        print(f"С телефона в той же сети: http://{local_ip()}:{args.port}/?key={key}")
        if addresses:
            print("Адреса в сети: " + ", ".join(addresses))
        print("Откройте Mini App по этой ссылке: с https-страницы Telegram "
              "блокирует запросы к http-адресу (смешанное содержимое).")
    print(f"Сервер сбора: {'MTProto' if cfg.telegram_mtproto_ready else 'веб-превью'}, "
          f"VK: {'да' if cfg.vk_token else 'нет'}")
    print(f"Фильтр телефонов: {', '.join(cfg.phone_prefixes) or 'без фильтра'}")
    print("Остановить: Ctrl+C")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nОстановлено.")
    finally:
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
