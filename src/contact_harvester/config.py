"""Конфигурация из переменных окружения и файла .env."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_UA = "ContactHarvester/0.1 (+contact-research; respects public-data limits)"


def load_dotenv(path: str | Path = ".env") -> dict[str, str]:
    """Минимальный загрузчик .env без внешних зависимостей.

    Читает в utf-8-sig: файлы, созданные в Windows (Notepad, PowerShell 5.1
    с -Encoding UTF8), начинаются с BOM, иначе первый ключ не распознаётся.
    """
    values: dict[str, str] = {}
    env_path = Path(path)
    if not env_path.is_file():
        return values
    for raw_line in env_path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip().lstrip("﻿")
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().lstrip("﻿")
        value = value.strip().strip('"').strip("'")
        if key:
            values[key] = value
            os.environ.setdefault(key, value)
    return values


def _env(key: str, default: str | None = None) -> str | None:
    value = os.environ.get(key)
    if value is None or value.strip() == "":
        return default
    return value.strip()


@dataclass
class Config:
    """Единая точка конфигурации для всех компонентов системы."""

    db_path: Path = field(default_factory=lambda: Path(_env("CH_DB_PATH", "./data/contacts.db") or "./data/contacts.db"))
    output_dir: Path = field(default_factory=lambda: Path(_env("CH_OUTPUT_DIR", "./data") or "./data"))
    rate_limit: float = field(default_factory=lambda: float(_env("CH_RATE_LIMIT", "1.0") or 1.0))
    user_agent: str = field(default_factory=lambda: _env("CH_USER_AGENT", DEFAULT_UA) or DEFAULT_UA)
    timeout: float = field(default_factory=lambda: float(_env("CH_TIMEOUT", "25") or 25))
    max_retries: int = field(default_factory=lambda: int(_env("CH_MAX_RETRIES", "3") or 3))
    suppress_file: Path = field(default_factory=lambda: Path(_env("CH_SUPPRESS_FILE", "./data/suppress.txt") or "./data/suppress.txt"))
    #: Разрешённые префиксы телефонов в E.164 (например, «+79»). Пусто — брать все.
    phone_prefixes: list[str] = field(
        default_factory=lambda: [
            item.strip()
            for item in (_env("CH_PHONE_PREFIXES", "+79") or "+79").split(",")
            if item.strip()
        ]
    )

    telegram_api_id: int | None = field(default_factory=lambda: _int_or_none(_env("CH_TELEGRAM_API_ID")))
    telegram_api_hash: str | None = field(default_factory=lambda: _env("CH_TELEGRAM_API_HASH"))
    telegram_phone: str | None = field(default_factory=lambda: _env("CH_TELEGRAM_PHONE"))
    #: Файл авторизованной MTProto-сессии Telethon.
    telegram_mtproto_session: Path = field(
        default_factory=lambda: Path(
            _env("CH_TELEGRAM_SESSION", "./data/tg_user.session") or "./data/tg_user.session"
        )
    )
    #: @username бота, которому назначают права администратора.
    telegram_bot_username: str = field(
        default_factory=lambda: _env("CH_TELEGRAM_BOT_USERNAME", "@kontakty_VK_bot")
        or "@kontakty_VK_bot"
    )
    #: Собирать участников чатов: список участников и авторы сообщений.
    telegram_members: bool = field(default_factory=lambda: _bool_env("CH_TG_MEMBERS", True))
    #: Сколько сообщений просматривать ради авторов, когда список участников скрыт.
    telegram_members_scan: int = field(
        default_factory=lambda: _int_or_none(_env("CH_TG_MEMBERS_SCAN")) or 40000
    )
    #: Сколько секунд тратить на постраничное чтение списка участников.
    #: У канала-рассылки список подписчиков читает только бот-администратор,
    #: запросов там сотни — поэтому бюджет настраивается.
    telegram_participants_seconds: int = field(
        default_factory=lambda: _int_env_or("CH_TG_PARTICIPANTS_SECONDS", 900)
    )
    #: Сколько сообщений проверять на списки реакций и голосов в опросах (0 — не проверять).
    telegram_reactions_scan: int = field(
        default_factory=lambda: _int_env_or("CH_TG_REACTIONS_SCAN", 8000)
    )
    #: Сколько профилей участников читать ради описаний (0 — не читать).
    telegram_bios_scan: int = field(
        default_factory=lambda: _int_env_or("CH_TG_BIOS_SCAN", 300)
    )
    #: Искать людей в других чатах через глобальный поиск Telegram.
    #: Нужен, когда список участников недоступен (канал-рассылка): люди,
    #: которые пишут о бренде в публичных группах, — это тоже лиды.
    telegram_global_search: bool = field(
        default_factory=lambda: _bool_env("CH_TG_GLOBAL_SEARCH", True)
    )
    #: Сколько страниц глобального поиска читать (страница — 100 сообщений).
    telegram_global_search_pages: int = field(
        default_factory=lambda: _int_env_or("CH_TG_GLOBAL_SEARCH_PAGES", 30)
    )
    #: Выгружать людей без публичного @username по их Telegram ID.
    telegram_id_contacts: bool = field(
        default_factory=lambda: _bool_env("CH_TG_ID_CONTACTS", True)
    )
    #: Обходить группы, которые нашлись в глобальном поиске: брать их участников
    #: и авторов сообщений. Это главный источник контактов, когда цель —
    #: канал-рассылка: подписчиков канала Telegram не показывает.
    telegram_related_chats: bool = field(
        default_factory=lambda: _bool_env("CH_TG_RELATED_CHATS", True)
    )
    #: Сколько связанных групп обходить за один проход.
    telegram_related_chats_max: int = field(
        default_factory=lambda: _int_env_or("CH_TG_RELATED_CHATS_MAX", 40)
    )
    #: Сколько участников брать из одной связанной группы.
    telegram_related_members: int = field(
        default_factory=lambda: _int_env_or("CH_TG_RELATED_MEMBERS", 12000)
    )
    #: Бюджет времени на обход связанных чатов, секунды.
    telegram_related_seconds: int = field(
        default_factory=lambda: _int_env_or("CH_TG_RELATED_SECONDS", 3600)
    )
    #: Сколько участников брать из привязанной группы канала. В группе
    #: обсуждений сидят сами подписчики — это самый прямой источник контактов
    #: для канала-рассылки, где Telegram список подписчиков не отдаёт.
    telegram_linked_members: int = field(
        default_factory=lambda: _int_env_or("CH_TG_LINKED_MEMBERS", 5000)
    )
    #: Сколько постов канала обходить по треду комментариев: общий обход группы
    #: идёт от свежих сообщений, и комментарии под старыми постами в нём теряются.
    telegram_comment_threads: int = field(
        default_factory=lambda: _int_env_or("CH_TG_COMMENT_THREADS", 400)
    )
    #: Сколько групп обсуждений связанных каналов обходить: в них пишут
    #: подписчики каналов про финансы, а список подписчиков самого канала закрыт.
    telegram_linked_groups: int = field(
        default_factory=lambda: _int_env_or("CH_TG_LINKED_GROUPS", 25)
    )
    #: Сколько карточек связанных чатов запрашивать за прогон. Карточка —
    #: отдельный запрос к Telegram, а он может обернуться флуд-паузой.
    telegram_related_cards: int = field(
        default_factory=lambda: _int_env_or("CH_TG_RELATED_CARDS", 60)
    )
    #: Сколько похожих каналов взять у Telegram: у них есть группы обсуждений.
    telegram_recommendations: int = field(
        default_factory=lambda: _int_env_or("CH_TG_RECOMMENDATIONS", 10)
    )
    #: Сколько разных запросов делать в глобальном поиске. Каждый запрос —
    #: до сотни сообщений, а в них авторы: людей становится больше.
    telegram_search_queries: int = field(
        default_factory=lambda: _int_env_or("CH_TG_SEARCH_QUERIES", 12)
    )
    #: Читать списки реакций в связанных чатах: реакторы не пишут, но читают
    #: канал — в списках участников их нет.
    telegram_chat_reactions: bool = field(
        default_factory=lambda: _bool_env("CH_TG_CHAT_REACTIONS", True)
    )
    #: Сколько смежных каналов обходить по треду комментариев: комментатор
    #: под постом финансового канала — его подписчик.
    telegram_related_comments: int = field(
        default_factory=lambda: _int_env_or("CH_TG_RELATED_COMMENTS", 12)
    )
    #: Сколько контактов взять из списка контактов самого аккаунта (0 — не
    #: брать). Это не подписчики канала, а отдельный источник с телефонами.
    telegram_account_contacts: int = field(
        default_factory=lambda: _int_env_or("CH_TG_ACCOUNT_CONTACTS", 0)
    )
    #: Бюджет ожидания при флуд-паузах Telegram, секунды. Раньше любая пауза
    #: обрывала сбор, и списки участников оставались неполными.
    telegram_flood_wait_budget: int = field(
        default_factory=lambda: _int_env_or("CH_TG_FLOOD_WAIT_BUDGET", 1800)
    )
    #: Максимальная пауза Telegram, которую готовы переждать за один раз,
    #: секунды. Бывает и по 300-900 секунд: такие паузы обрывали этап.
    telegram_max_flood_wait: int = field(
        default_factory=lambda: _int_env_or("CH_TG_MAX_FLOOD_WAIT", 120)
    )
    #: Файл со списком источников, которые пользователь исключил в Mini App.
    telegram_excluded_file: Path = field(
        default_factory=lambda: Path(
            _env("CH_TG_EXCLUDED_FILE", "./data/excluded_sources.json") or "./data/excluded_sources.json"
        )
    )
    #: Класть в выгрузку найденные сайты и ссылки на YouTube (off — только контакты).
    export_include_links: bool = field(
        default_factory=lambda: _bool_env("CH_EXPORT_INCLUDE_LINKS", True)
    )
    #: Токен собственного бота — вход в Telegram без номера телефона.
    telegram_bot_token: str | None = field(default_factory=lambda: _env("CH_TELEGRAM_BOT_TOKEN"))
    #: Файл состояния буфера обновлений бота (offset + непрочитанные сообщения).
    telegram_bot_state: Path = field(
        default_factory=lambda: Path(_env("CH_TELEGRAM_BOT_STATE", "./data/tg_bot_state.json") or "./data/tg_bot_state.json")
    )

    vk_token: str | None = field(default_factory=lambda: _env("CH_VK_ACCESS_TOKEN"))

    default_region: str = field(default_factory=lambda: _env("CH_PHONE_REGION", "RU") or "RU")

    def ensure_dirs(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.output_dir.mkdir(parents=True, exist_ok=True)

    @property
    def telegram_mtproto_ready(self) -> bool:
        return bool(self.telegram_api_id and self.telegram_api_hash)

    @property
    def telegram_bot_ready(self) -> bool:
        """Вход через бота возможен, если задан токен."""
        return bool(self.telegram_bot_token)


def _int_or_none(value: str | None) -> int | None:
    try:
        return int(value) if value else None
    except (TypeError, ValueError):
        return None


def _int_env_or(key: str, default: int) -> int:
    """Переменная окружения как целое число; 0 сохраняется — это «выключено»."""
    value = _int_or_none(_env(key))
    return default if value is None else value


def _bool_env(key: str, default: bool) -> bool:
    """Переменная окружения как «да/нет»: off, 0, no, false, нет — выключено."""
    value = _env(key)
    if value is None:
        return default
    return value.strip().lower() not in {"0", "off", "no", "false", "нет", "выкл"}


def load_config(dotenv: str | Path = ".env") -> Config:
    load_dotenv(dotenv)
    return Config()
