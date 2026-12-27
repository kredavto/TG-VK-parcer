"""Источник Telegram: анонимный веб-превью t.me/s/ и (опционально) MTProto.

Веб-бэкенд не требует авторизации и читает открытые каналы и публичные группы.
MTProto-бэкенд (Telethon) нужен для закрытых чатов, комментариев и глубокой
истории — активируется наличием api_id/api_hash.
"""

from __future__ import annotations

import html as html_module
import json
import logging
import re
import time
from pathlib import Path
from typing import Iterator
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from ..engine import guess_company, guess_website
from ..http_client import HttpClient
from ..models import RawItem, Source
from .base import BaseSource

logger = logging.getLogger(__name__)

#: Больше участников в выгрузку не берём — защита от чатов на сотни тысяч человек.
MEMBERS_HARD_LIMIT = 50000

#: Сколько страниц по 100 человек читаем в списке реакций одного сообщения.
REACTIONS_PAGES = 5

#: Предел запросов к Telegram за списками реакций и голосов за один прогон.
REACTIONS_REQUESTS = 2500

#: Сколько секунд тратим на списки реакций и голосов за один прогон.
REACTIONS_SECONDS = 1500

#: Сколько секунд тратим на описания профилей участников за один прогон.
BIOS_SECONDS = 900

#: Сколько страниц по 100 сообщений читаем в глобальном поиске Telegram.
GLOBAL_SEARCH_PAGES = 8

#: Сколько секунд тратим на глобальный поиск за один прогон.
GLOBAL_SEARCH_SECONDS = 300

#: Сколько разных запросов делаем за один прогон.
GLOBAL_SEARCH_QUERIES = 12

#: Сколько сообщений в каждом связанном чате проверяем на списки реакций.
#: Реакторы — отдельная группа людей: они не пишут, но голосуют за посты,
#: а значит читают канал и почти наверняка на него подписаны.
CHAT_REACTION_MESSAGES = 3

#: Предел запросов к Telegram за списками реакций в связанных чатах.
CHAT_REACTION_REQUESTS = 300

#: Сколько секунд тратим на списки реакций в связанных чатах.
CHAT_REACTION_SECONDS = 600

#: Сколько каналов смежных тематик обходим по треду комментариев. Комментаторы
#: под постами финансовых каналов — подписчики этих каналов.
RELATED_COMMENT_CHANNELS = 12

#: Сколько постов каждого смежного канала читаем по треду комментариев.
RELATED_COMMENT_POSTS = 8

#: Сколько контактов из списка контактов аккаунта берём (0 — не брать).
TOP_CONTACTS = 0

#: Сколько участников берём из привязанной группы канала. В группе обсуждений
#: сидят сами подписчики канала — это самый прямой источник контактов.
LINKED_MEMBERS = 5000

#: Сколько постов канала обходим по треду комментариев. Общий обход группы
#: идёт от свежих сообщений, а комментарии под старыми постами в нём теряются.
COMMENT_THREADS = 400

#: Сколько групп обсуждений связанных каналов обходить за прогон. У каналов
#: про финансы есть группы обсуждений — там подписчики пишут и комментируют.
LINKED_GROUPS = 25

#: Сколько карточек связанных чатов запрашивать за прогон. Карточка — это
#: отдельный запрос к Telegram, а каждый такой запрос может упереться в
#: флуд-паузу в 20-30 секунд. Поэтому карточки берём только у самых
#: релевантных чатов, а не у всех найденных.
RELATED_CARDS = 60

#: Сколько похожих каналов взять у Telegram: у смежных финансовых каналов
#: есть группы обсуждений, а в них пишут люди с той же тематикой.
RECOMMENDATIONS = 10

#: Сколько комментариев читаем под одним постом.
COMMENT_THREAD_LIMIT = 60

#: Сколько секунд тратим на обход тредов комментариев.
COMMENT_THREAD_SECONDS = 900

#: Максимальная пауза, которую готовы переждать при флуд-ошибке Telegram.
MAX_FLOOD_WAIT = 120

#: Сколько раз один обход истории готов перезапустить после флуд-паузы.
HISTORY_FLOOD_RESTARTS = 5

#: Суммарный бюджет ожидания при флуд-ошибках за один прогон, секунды.
FLOOD_WAIT_BUDGET = 240

#: Сколько секунд тратим на постраничное чтение списка участников.
PARTICIPANTS_SECONDS = 900

#: Сколько связанных групп обходим за один прогон.
RELATED_CHATS_MAX = 12

#: Сколько участников берём из одной связанной группы.
RELATED_MEMBERS = 1500

#: Бюджет времени на обход связанных чатов, секунды.
RELATED_SECONDS = 900

#: Сколько страниц по 100 сообщений читаем в каждом связанном чате.
RELATED_CHAT_PAGES = 3

#: Сколько страниц участников перебираем на одну букву имени.
RELATED_PREFIX_PAGES = 6

#: Сколько запросов к Telegram допускаем на одну группу при добирании участников.
RELATED_PREFIX_REQUESTS = 300

#: Сколько профилей авторов читаем за один проход (по запросу на человека).
AUTHOR_PROFILES_MAX = 12

#: Бюджет времени на чтение профилей авторов, секунды.
AUTHOR_PROFILES_SECONDS = 60

#: Префиксы имени для добора участников: список участников Telegram отдаёт
#: неполно, а поиск по имени добирает остальных (по букве, потом по двум).
_MEMBER_PREFIXES = tuple(
    "abcdefghijklmnopqrstuvwxyz0123456789"
    "абвгдеёжзийклмнопрстуфхцчшщъыьэюя"
)

#: Слова-приметы, которые не добавляют смысла к поисковому запросу.
_SEARCH_STOP_WORDS = {
    "official", "channel", "chat", "group", "news", "telegram", "tg", "the", "and",
    "for", "from", "with", "live", "blog", "media", "hub", "center", "centre",
    "официальный", "официально", "канал", "канала", "каналу", "чат", "чата",
    "группа", "группы", "новости", "новостей", "телеграм", "лента", "блог",
    "медиа", "хаб", "центр",
}

#: Служебные слова в названиях компаний: «Freedom Holding Corp» -> «Freedom Holding».
_BRAND_STOP_WORDS = _SEARCH_STOP_WORDS | {
    "corp", "corporation", "ltd", "llc", "plc", "inc", "incorporated", "company",
}

#: Латиница -> кириллица: русские чаты пишут бренд транслитерацией
#: («FREEDOM FINANCE» -> «ФРЕДОМ ФИНАНС»), и там людей заметно больше.
_LATIN_TO_CYRILLIC = {
    "a": "а", "b": "б", "c": "ц", "d": "д", "e": "е", "f": "ф", "g": "г", "h": "х",
    "i": "и", "j": "дж", "k": "к", "l": "л", "m": "м", "n": "н", "o": "о", "p": "п",
    "q": "к", "r": "р", "s": "с", "t": "т", "u": "у", "v": "в", "w": "в", "x": "х",
    "y": "ы", "z": "з",
}

#: Слова брендов с русским написанием: пословная транслитерация дала бы
#: «ФРЕЕДОМ ФИНАНЦЕ», а в чатах пишут «ФРЕДОМ ФИНАНС».
_BRAND_WORDS_RU = {
    "freedom": "фридом", "free": "фри", "finance": "финанс", "financial": "финансовый",
    "trading": "трейдинг", "trade": "трейд", "broker": "брокер", "brokerage": "брокер",
    "market": "маркет", "markets": "маркеты", "group": "груп", "capital": "капитал",
    "invest": "инвест", "investment": "инвестиции", "money": "мани", "bank": "банк",
    "stock": "сток", "stocks": "стоки", "crypto": "крипто", "forex": "форекс",
    "official": "официальный", "company": "компания", "global": "глобал",
    "holding": "холдинг", "news": "новости", "blog": "блог", "channel": "канал",
    "club": "клуб", "oil": "нефть", "gold": "золото", "currency": "валюта",
}

#: Участник без публичного @username — контактом считаем его Telegram ID.
_ID_CONTACT_PREFIX = "tg:"

#: Сообщения, в которых скорее всего есть контакты — для них смотрим профиль автора.
_CONTACTISH = re.compile(
    r"@[\w]{3,}|\+?\d[\d\s\-()]{9,}\d|https?://|[\w.+-]+@[\w-]+\.[\w.]{2,}",
    re.IGNORECASE,
)

_TG_URL_RE = re.compile(
    r"^(?:https?://)?(?:www\.|m\.)?(?:t|telegram)\.(?:me|com)/(?P<target>[A-Za-z0-9_+\-/]+)",
    re.IGNORECASE,
)

#: Пригласительная ссылка: t.me/+hash или t.me/joinchat/hash.
_TG_INVITE_RE = re.compile(
    r"^(?:https?://)?(?:www\.|m\.)?(?:t|telegram)\.(?:me|com)/(?:\+|joinchat/)(?P<hash>[A-Za-z0-9_\-]+)",
    re.IGNORECASE,
)


def parse_telegram_invite(target: str) -> str:
    """Хэш приглашения из ссылки t.me/+hash или t.me/joinchat/hash.

    Для остальных целей (публичный @username, числовой id) возвращает пустую строку.
    """
    match = _TG_INVITE_RE.match(str(target or "").strip())
    return match.group("hash") if match else ""


def parse_telegram_target(target: str) -> tuple[str, str]:
    """Разбирает цель вида @channel, t.me/chat, https://t.me/chat/123 -> (username, message_id)."""
    target = target.strip()
    message_id = ""
    match = _TG_URL_RE.match(target)
    if match:
        parts = [p for p in match.group("target").split("/") if p]
        if not parts:
            raise ValueError(f"Не удалось разобрать ссылку Telegram: {target}")
        username = parts[0]
        if len(parts) > 1 and parts[1].isdigit():
            message_id = parts[1]
        if username.startswith("+") or username.lower() == "joinchat":
            raise ValueError(
                "Пригласительные ссылки (t.me/+) читает только MTProto-сессия — "
                "публичное превью их не открывает"
            )
    else:
        username = target.lstrip("@").strip("/")
        if "/" in username:
            username, _, rest = username.partition("/")
            if rest.isdigit():
                message_id = rest
    if not username:
        raise ValueError(f"Пустой username в цели: {target}")
    return username, message_id


class TelegramWebSource(BaseSource):
    """Чтение открытых чатов Telegram через публичное превью t.me/s/<username>."""

    platform = "telegram"

    def __init__(self, client: HttpClient) -> None:
        self.client = client

    def resolve(self, target: str) -> Source:
        username, _ = parse_telegram_target(target)
        return Source(
            platform=self.platform,
            key=username,
            title=username,
            url=f"https://t.me/{username}",
            meta={"backend": "web_preview"},
        )

    def iter_items(self, source: Source, limit: int = 500) -> Iterator[RawItem]:
        username = source.key
        before: str | None = None
        seen_ids: set[str] = set()
        produced = 0

        while produced < limit:
            url = f"https://t.me/s/{username}"
            if before:
                url += f"?before={before}"

            response = self.client.get(url)
            if response.status_code != 200:
                logger.warning("t.me вернул %s для %s", response.status_code, url)
                return

            soup = BeautifulSoup(response.text, "lxml")
            blocks = soup.select("div.tgme_widget_message[data-post]")
            if not blocks:
                logger.info("Нет сообщений в превью %s (конец истории или закрытый чат)", username)
                return

            # Название канала из заголовка превью — попадёт в выгрузку.
            page_title = self._page_title(soup)
            if page_title:
                source.title = page_title

            page_ids: list[int] = []
            fresh = 0

            for block in blocks:
                post = block.get("data-post", "")
                if not post or post in seen_ids:
                    continue
                seen_ids.add(post)

                message_id = post.split("/")[-1]
                if message_id.isdigit():
                    page_ids.append(int(message_id))

                text = self._extract_text(block)
                if not text:
                    continue

                author = self._extract_text(block, ".tgme_widget_message_owner_name")
                date = self._extract_datetime(block)
                link = self._extract_link(block, username)

                yield RawItem(
                    platform=self.platform,
                    source_key=username,
                    external_id=post,
                    text=text,
                    kind="message",
                    url=link,
                    author=author,
                    published_at=date,
                    meta={"backend": "web_preview"},
                )
                produced += 1
                fresh += 1
                if produced >= limit:
                    return

            if not page_ids:
                return

            oldest = min(page_ids)
            next_before = str(oldest)
            # Страница не сдвинулась — история закончилась
            if before is not None and next_before == before:
                return
            if fresh == 0:
                return
            before = next_before

    @staticmethod
    def _extract_text(block: BeautifulSoup, selector: str = ".tgme_widget_message_text") -> str:
        node = block.select_one(selector)
        if not node:
            return ""
        text = node.get_text("\n", strip=True)
        return html_module.unescape(text).strip()

    @staticmethod
    def _page_title(soup: BeautifulSoup) -> str:
        """Название канала из заголовка публичного превью."""
        node = soup.select_one("meta[property='og:title']")
        if node and node.get("content"):
            return html_module.unescape(node["content"]).strip()
        if soup.title and soup.title.string:
            title = soup.title.string.strip()
            # «Put_Invest | Инвестиции – Telegram» -> «Put_Invest | Инвестиции»
            return re.sub(r"\s*[–—-]\s*Telegram\s*$", "", title).strip()
        return ""

    @staticmethod
    def _extract_datetime(block: BeautifulSoup) -> str:
        node = block.select_one("time[datetime]")
        if node:
            return node.get("datetime", "")
        node = block.select_one(".tgme_widget_message_date time")
        return node.get("datetime", "") if node else ""

    @staticmethod
    def _extract_link(block: BeautifulSoup, username: str) -> str:
        node = block.select_one(".tgme_widget_message_date[href]")
        if node and node.get("href"):
            return node["href"]
        post = block.get("data-post", "")
        return f"https://t.me/{post}" if post else f"https://t.me/{username}"


class TelegramMTProtoSource(BaseSource):
    """Чтение Telegram через MTProto (Telethon).

    Требует api_id/api_hash и авторизованной сессии (data/tg_user.session).
    Даёт доступ к закрытым чатам, комментариям и полной истории.
    """

    platform = "telegram"

    def __init__(
        self,
        *,
        api_id: int,
        api_hash: str,
        phone: str | None = None,
        session_path: str | Path = "./data/tg_user.session",
        bot_username: str = "@kontakty_VK_bot",
        members: bool = True,
        members_scan: int = 20000,
        participants_seconds: int = PARTICIPANTS_SECONDS,
        reactions_scan: int = 2000,
        bios_scan: int = 0,
        global_search: bool = True,
        global_search_pages: int = GLOBAL_SEARCH_PAGES,
        id_contacts: bool = True,
        related_chats: bool = True,
        related_chats_max: int = RELATED_CHATS_MAX,
        related_members: int = RELATED_MEMBERS,
        related_seconds: int = RELATED_SECONDS,
        linked_members: int = LINKED_MEMBERS,
        comment_threads: int = COMMENT_THREADS,
        flood_wait_budget: int = FLOOD_WAIT_BUDGET,
        max_flood_wait: int = MAX_FLOOD_WAIT,
        linked_groups: int = LINKED_GROUPS,
        related_cards: int = RELATED_CARDS,
        recommendations: int = RECOMMENDATIONS,
        search_queries: int = GLOBAL_SEARCH_QUERIES,
        chat_reactions: bool = True,
        related_comments: int = RELATED_COMMENT_CHANNELS,
        top_contacts: int = TOP_CONTACTS,
        account_contacts: int = 0,
        bot_token: str | None = None,
        bot_session_path: str | Path = "./data/bot.session",
        excluded_file: str | Path | None = None,
    ) -> None:
        try:
            from telethon import TelegramClient  # type: ignore import-not-found
        except ImportError as exc:  # pragma: no cover - зависит от окружения
            raise RuntimeError(
                "Telethon не установлен. Выполните: pip install 'contact-harvester[telegram]'"
            ) from exc

        if not api_id or not api_hash:
            raise RuntimeError(
                "MTProto: нужны api_id и api_hash (CH_TELEGRAM_API_ID / CH_TELEGRAM_API_HASH)."
            )

        session_file = str(session_path)
        if not session_file.endswith(".session"):
            session_file += ".session"
        # Telethon по умолчанию сам ждёт при FloodWait (до 60 с на запрос) и
        # повторяет попытку. В массовом обходе групп это превращалось в
        # многочасовой простой без единого результата. Поэтому ждём только
        # короткие паузы, а длинные обрабатываем как отказ — сбор идёт дальше.
        self._client = TelegramClient(
            session_file,
            int(api_id),
            api_hash,
            flood_sleep_threshold=0,
            request_retries=1,
        )
        self._phone = phone
        self._bot_username = bot_username
        self._api_id = int(api_id)
        self._api_hash = str(api_hash)
        # Токен бота и его сессия: если бот назначен администратором канала,
        # он читает полный список подписчиков — путь к полному покрытию.
        self._bot_token = str(bot_token).strip() if bot_token else ""
        bot_session = str(bot_session_path)
        if not bot_session.endswith(".session"):
            bot_session += ".session"
        self._bot_session_path = bot_session
        self._bot_client: object | None = None
        # Участники чата: список из API плюс авторы сообщений. Сколько сообщений
        # просматривать ради авторов, когда список участников скрыт.
        self._members = bool(members)
        self._members_scan = max(0, int(members_scan))
        # Бюджет времени на постраничное чтение списка участников.
        # Список подписчиков канала читает только бот-администратор,
        # а запросов там сотни — жёсткий лимит обрезал бы список.
        self._participants_seconds = max(60, int(participants_seconds))
        # Сколько сообщений проверять на списки реакций и голосов в опросах.
        self._reactions_scan = max(0, int(reactions_scan))
        # Сколько профилей участников читать ради описаний (0 — не читать).
        self._bios_scan = max(0, int(bios_scan))
        # Глобальный поиск: люди из других публичных чатов, где упоминается бренд.
        self._global_search = bool(global_search)
        self._global_search_pages = max(1, int(global_search_pages))
        # Выгружать ли людей без публичного @username (по их Telegram ID).
        self._id_contacts = bool(id_contacts)
        # Связанные группы: обходим чаты, найденные глобальным поиском, и берём
        # их участников и авторов сообщений. Для канала-рассылки это основной
        # источник контактов: Telegram не показывает подписчиков канала.
        self._related_chats = bool(related_chats)
        self._related_chats_max = max(0, int(related_chats_max))
        self._related_members = max(0, int(related_members))
        self._related_seconds = max(30, int(related_seconds))
        # Привязанная группа канала: её участники — самые близкие подписчики.
        self._linked_members = max(0, int(linked_members))
        # Сколько постов канала обходим по треду комментариев.
        self._comment_threads = max(0, int(comment_threads))
        # Бюджет ожидания при флуд-ошибках Telegram: раньше любая пауза
        # обрывала сбор, и списки участников оставались неполными.
        self._flood_wait_budget = max(0, int(flood_wait_budget))
        self._flood_wait_spent = 0
        # Максимальная пауза, которую готовы переждать за один раз: бывает
        # и 300-900 секунд, а такие паузы раньше обрывали этап целиком.
        self._max_flood_wait = max(1, int(max_flood_wait))
        # Сколько групп обсуждений связанных каналов обходить: в них пишут
        # подписчики этих каналов, а список подписчиков самого канала закрыт.
        self._linked_groups = max(0, int(linked_groups))
        # Сколько карточек связанных чатов запрашивать: каждый запрос к
        # Telegram рискует обернуться флуд-паузой в полминуты.
        self._related_cards = max(0, int(related_cards))
        # Сколько похожих каналов взять у Telegram — у них тоже есть группы
        # обсуждений с живыми людьми.
        self._recommendations = max(0, int(recommendations))
        # Сколько разных запросов делаем в глобальном поиске: каждый запрос —
        # это до сотни сообщений, а в них авторы.
        self._search_query_limit = max(1, int(search_queries))
        # Списки реакций в связанных чатах: реакторы не пишут, но читают.
        self._chat_reactions = bool(chat_reactions)
        # Комментарии под постами смежных каналов: комментаторы — подписчики.
        self._related_comments = max(0, int(related_comments))
        # Контакты из списка контактов аккаунта (0 — не брать).
        self._top_contacts = max(0, int(top_contacts))
        # Сколько контактов самого аккаунта взять (0 — не брать). Это не
        # подписчики канала, а отдельный источник с телефонами.
        self._account_contacts_limit = max(0, int(account_contacts))
        # Бюджет запросов на списки реакций в связанных чатах.
        self._chat_reaction_budget = CHAT_REACTION_REQUESTS
        self._chat_reaction_deadline = 0.0
        # Источники, которые пользователь исключил в Mini App: их не обходим.
        self._excluded_file = Path(excluded_file) if excluded_file else None
        # Откуда найден каждый человек: id -> название чата.
        self._origin: dict[str, str] = {}
        # Адрес чата, где нашли человека: id -> ссылка.
        self._origin_url: dict[str, str] = {}
        # Пояснения для приложения: почему участников меньше, чем в счётчике чата.
        self.notes: list[str] = []
        # Живой прогресс обхода: сколько людей уже нашли и на каком этапе.
        # Приложение показывает его, пока база прогона ещё пуста.
        self.progress: dict[str, object] = {}
        # Telethon запрещает менять event loop после подключения, поэтому
        # используем один переиспользуемый loop на весь жизненный цикл.
        self._loop: "asyncio.AbstractEventLoop | None" = None
        # Чаты, открытые по пригласительной ссылке: ключ -> entity. Числовой id
        # без access_hash через get_entity не найти, поэтому держим объект.
        self._invite_entities: dict[str, object] = {}

    def _get_loop(self) -> "asyncio.AbstractEventLoop":
        import asyncio

        if self._loop is None:
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
        return self._loop

    def _run(self, coro: object) -> object:
        """Синхронный запуск асинхронной операции в одном event loop."""
        return self._get_loop().run_until_complete(coro)  # type: ignore[arg-type]

    async def _ensure_connected(self) -> None:
        """Подключение держим между вызовами: Telethon не любит переподключений."""
        if not self._client.is_connected():
            await self._client.connect()

    def resolve(self, target: str) -> Source:
        invite = parse_telegram_invite(target)
        if invite:
            entity = self._run(self._resolve_invite(invite, target))  # type: ignore[arg-type]
            key = self._peer_key(entity)
            self._invite_entities[key] = entity
            return Source(
                platform=self.platform,
                key=key,
                title=self._entity_title(entity, key),
                url=self._chat_url(key),
                meta={"backend": "mtproto", "invite": invite},
            )
        username, _ = parse_telegram_target(target)
        return Source(
            platform=self.platform,
            key=username,
            title=username,
            url=self._chat_url(username),
            meta={"backend": "mtproto"},
        )

    async def _resolve_invite(self, invite_hash: str, target: str) -> object:
        """Чат по пригласительной ссылке — только чтение, без вступления.

        Аккаунт должен уже состоять в чате: по приглашению парсер не вступает
        сам, чтобы не добавлять человека в чаты без его решения.
        """
        from telethon.tl import functions, types  # type: ignore import-not-found

        await self._ensure_connected()
        if not await self._client.is_user_authorized():
            raise RuntimeError(
                "MTProto: сессия не авторизована. Выполните scripts/tg_qr_login.py — "
                "вход по QR-коду или запросу кода входа."
            )
        try:
            info = await self._client(functions.messages.CheckChatInviteRequest(hash=invite_hash))
        except Exception as exc:  # noqa: BLE001 - пользователю важнее понятный текст
            raise ValueError(f"не удалось проверить приглашение: {exc}") from exc
        if isinstance(info, types.ChatInviteAlready):
            return info.chat
        title = str(getattr(info, "title", "") or "чат по приглашению")
        if getattr(info, "request_needed", False):
            raise ValueError(
                f"«{title}»: вступление по заявке — откройте ссылку в Telegram "
                "и дождитесь одобрения"
            )
        raise ValueError(
            f"«{title}»: аккаунт не состоит в чате — откройте ссылку в Telegram, "
            "вступите и повторите парсинг"
        )

    @staticmethod
    def _peer_key(entity: object) -> str:
        """Ключ чата: -100… для каналов и супергрупп, -… для обычных групп."""
        from telethon.tl import types  # type: ignore import-not-found

        raw_id = int(getattr(entity, "id", 0) or 0)
        if isinstance(entity, types.Channel):
            return f"-100{raw_id}"
        if isinstance(entity, types.Chat):
            return f"-{raw_id}"
        return str(raw_id)

    @staticmethod
    def _is_peer_id(value: str) -> bool:
        """Чат без публичного @username адресуется числовым id (-100…)."""
        return bool(re.fullmatch(r"-?\d{5,}", value.strip()))

    @classmethod
    def _chat_url(cls, username: str) -> str:
        if cls._is_peer_id(username):
            raw = username.strip().lstrip("-")
            if raw.startswith("100"):
                raw = raw[3:]
            return f"https://t.me/c/{raw}"
        return f"https://t.me/{username}"

    @classmethod
    def _resolve_entity(cls, client: object, username: str) -> object:
        if cls._is_peer_id(username):
            return client.get_entity(int(username))
        return client.get_entity(username)

    @staticmethod
    def _chat_kind(entity: object) -> str:
        """Тип чата: канал / группа / личный чат / бот."""
        from telethon.tl import types  # type: ignore import-not-found

        if isinstance(entity, types.Channel):
            return "канал" if entity.broadcast else "группа"
        if isinstance(entity, types.Chat):
            return "чат"
        if isinstance(entity, types.User):
            return "бот" if entity.bot else "пользователь"
        return ""

    @staticmethod
    def _entity_title(entity: object, fallback: str = "") -> str:
        """Название канала/чата; у ботов и людей — имя, у каналов — заголовок."""
        title = getattr(entity, "title", "") or ""
        if title:
            return str(title)
        parts = [
            str(getattr(entity, attr, "") or "")
            for attr in ("first_name", "last_name")
        ]
        name = " ".join(part for part in parts if part).strip()
        if name:
            return name
        return str(getattr(entity, "username", "") or fallback)

    @staticmethod
    def _is_bot(entity: object) -> bool:
        """Чат с ботом: такой источник исключается из разбора."""
        from telethon.tl import types  # type: ignore import-not-found

        return isinstance(entity, types.User) and bool(entity.bot)

    def should_skip(self, target: str) -> bool:
        """Ботов и их диалоги не разбираем."""
        if parse_telegram_invite(target):
            # Приглашение ведёт в группу или канал; ботов отсеет iter_items,
            # а лишний запрос к Telegram здесь не нужен.
            return False
        username, _ = parse_telegram_target(target)

        async def _work() -> bool:
            await self._ensure_connected()
            try:
                entity = await self._resolve_entity(self._client, username)
            except Exception:  # noqa: BLE001 - неизвестная цель не значит бот
                return False
            return self._is_bot(entity)

        return bool(self._run(_work()))  # type: ignore[arg-type]

    def account(self) -> dict:
        """Данные авторизованного аккаунта."""

        async def _work() -> dict:
            await self._ensure_connected()
            if not await self._client.is_user_authorized():
                raise RuntimeError(
                    "MTProto: сессия не авторизована. Выполните scripts/tg_qr_login.py — "
                    "вход по QR-коду или запросу кода входа."
                )
            me = await self._client.get_me()
            return {
                "id": me.id,
                "username": getattr(me, "username", "") or "",
                "first_name": getattr(me, "first_name", "") or "",
                "last_name": getattr(me, "last_name", "") or "",
            }

        return self._run(_work())  # type: ignore[return-value]

    def folder_chats(self, folder: str) -> list[dict]:
        """Состав папки Telegram: название, @username, тип и id чата."""

        async def _work() -> list[dict]:
            from telethon.tl import functions, types  # type: ignore import-not-found

            await self._ensure_connected()
            if not await self._client.is_user_authorized():
                raise RuntimeError(
                    "MTProto: сессия не авторизована. Выполните scripts/tg_qr_login.py."
                )

            filters = await self._client(functions.messages.GetDialogFiltersRequest())
            wanted = folder.strip().lower()
            peers: list[object] = []
            available: list[str] = []
            for filt in filters.filters:
                title = getattr(filt, "title", "")
                text = getattr(title, "text", None)
                title_text = text if isinstance(text, str) else str(title or "")
                if not hasattr(filt, "include_peers"):
                    continue
                available.append(title_text)
                if title_text.strip().lower() == wanted:
                    peers = list(filt.include_peers or [])

            if not peers:
                raise RuntimeError(
                    f"Папка «{folder}» не найдена. Доступные: " + ", ".join(available)
                )

            rows: list[dict] = []
            for peer in peers:
                try:
                    entity = await self._client.get_entity(peer)
                except Exception:  # noqa: BLE001 - чат мог быть недоступен
                    continue
                if self._is_bot(entity):
                    # Чаты с ботами в разбор не идут.
                    continue
                username = getattr(entity, "username", "") or ""
                is_channel = isinstance(entity, types.Channel)
                rows.append(
                    {
                        "title": self._entity_title(entity),
                        "username": username,
                        "kind": (
                            "канал"
                            if is_channel and entity.broadcast
                            else "группа"
                            if is_channel
                            else "чат"
                        ),
                        "id": getattr(entity, "id", 0),
                        "target": username or (f"-100{entity.id}" if is_channel else ""),
                        "is_admin": getattr(entity, "admin_rights", None) is not None,
                    }
                )
            return rows

        return self._run(_work())  # type: ignore[return-value]

    def bot_membership(self, target: str) -> str:
        """Статус бота в чате: administrator / member / нет-доступа."""
        from telethon import errors  # type: ignore import-not-found
        from telethon.tl import functions, types  # type: ignore import-not-found

        async def _work() -> str:
            await self._ensure_connected()
            chat = await self._client.get_input_entity(target)
            bot = await self._client.get_input_entity(self._bot_username)
            try:
                participant = await self._client(
                    functions.channels.GetParticipantRequest(channel=chat, participant=bot)
                )
            except errors.UserNotParticipantError:
                return "нет-доступа (бот не состоит в чате)"
            except errors.ChannelPrivateError:
                return "нет-доступа (чат закрыт)"
            except errors.ChatAdminRequiredError:
                # Проверить состав участников в чужом чате может только админ.
                return "неизвестно (нужны права администратора в чате)"
            if isinstance(participant.participant, types.ChannelParticipantCreator):
                return "creator"
            if isinstance(participant.participant, types.ChannelParticipantAdmin):
                return "administrator"
            return "member"

        return self._run(_work())  # type: ignore[return-value]

    def reset_run_budget(self) -> None:
        """Обнулить счётчик ожидания при флуд-паузах.

        Источник живёт дольше одного прогона, а бюджет ожидания общий:
        первый долгий прогон выбирал его целиком, и следующий начинал с
        нуля терпения — каждая пауза Telegram обрывала этап, и списки
        участников, комментарии, реакции и биографии оставались пустыми.
        """
        self._flood_wait_spent = 0

    def iter_items(self, source: Source, limit: int = 500) -> Iterator[RawItem]:
        username = source.key

        async def _work() -> list[RawItem]:
            self.reset_run_budget()
            logger.info(
                "Сбор «%s»: ожидание при флуд-паузах %s с (за раз до %s с), "
                "бюджет списка участников %s с",
                username,
                self._flood_wait_budget,
                getattr(self, "_max_flood_wait", MAX_FLOOD_WAIT),
                getattr(self, "_participants_seconds", PARTICIPANTS_SECONDS),
            )
            await self._ensure_connected()
            if not await self._client.is_user_authorized():
                raise RuntimeError(
                    "MTProto: сессия не авторизована. Выполните scripts/tg_qr_login.py — "
                    "вход по QR-коду или запросу кода входа."
                )
            entity = self._invite_entities.get(username)
            if entity is None:
                entity = await self._resolve_entity(self._client, username)
            if self._is_bot(entity):
                # Диалоги с ботами не разбираем.
                return []
            title = self._entity_title(entity, username)
            if title:
                # Реальное название канала/чата — попадёт в выгрузку.
                source.title = title
            source.meta = {
                **dict(source.meta),
                "username": getattr(entity, "username", "") or username,
                "chat_kind": self._chat_kind(entity),
            }

            rows: list[RawItem] = []
            bios: list[RawItem] = []
            authors: dict[str, object] = {}
            members: dict[str, object] = {}
            # Сообщения с реакциями и открытыми опросами: (число реакций, id).
            reacted: list[tuple[int, int]] = []
            polls: list[int] = []

            # Полная карточка чата: описание, счётчик участников, скрыт ли список
            # и есть ли привязанная группа для комментариев.
            full = await self._full_chat(entity)
            about = str(full.get("about") or "")
            participants_count = int(full.get("participants_count") or 0)
            hidden = bool(full.get("hidden"))
            linked_chat_id = int(full.get("linked_chat_id") or 0)
            if about:
                source.meta = {**dict(source.meta), "description": about}
                bios.append(
                    RawItem(
                        platform=self.platform,
                        source_key=username,
                        external_id=f"desc:{username}",
                        text=about,
                        kind="bio",
                        url=self._chat_url(username),
                        author=title,
                        published_at="",
                        meta={"backend": "mtproto", "entity": type(entity).__name__},
                    )
                )

            # Участники: сначала список из API. Если Telegram отдал его целиком,
            # историю ради авторов не читаем; если список скрыт (видны только
            # администраторы) — берём авторов сообщений.
            api_members: list[object] = []
            api_total = 0
            complete = False
            if self._members:
                listed = await self._participants(entity, username)
                api_total = len(listed)
                api_members = [user for user in listed if self._is_human(user)]
                complete = bool(participants_count) and len(api_members) >= participants_count * 0.9

            # Сообщения идут одним проходом: первые limit текстовых сообщений
            # становятся элементами с контактами, а авторы всех остальных нужны
            # для участников — Telegram нередко скрывает список участников.
            scan = int(limit)
            if self._members and not complete:
                scan = max(int(limit), int(self._members_scan))
            # id постов канала: по ним потом читаем треды комментариев.
            posts: list[int] = []
            iterated = await self._scan_messages(
                entity,
                username,
                limit=limit,
                scan=scan,
                rows=rows,
                members=members,
                authors=authors,
                reacted=reacted,
                polls=polls,
                collect_reactions=self._members and not complete,
                posts=posts,
            )
            self._set_progress("история канала", members, rows)

            # Канал-рассылка: посты идут от имени канала, а люди пишут в
            # комментариях — они живут в привязанной группе, если она есть.
            linked_members = 0
            if linked_chat_id and self._members:
                linked_members = await self._scan_linked_chat(
                    linked_chat_id,
                    username,
                    limit=min(int(limit), 5000),
                    scan=scan,
                    rows=rows,
                    members=members,
                    reacted=reacted,
                    polls=polls,
                    posts=posts,
                )
                self._set_progress("группа обсуждений канала", members, rows)

            profiles = await self._author_profiles(authors)
            for row in rows:
                profile = profiles.get(str(row.meta.get("author_id") or ""))
                if not profile:
                    continue
                if profile.get("company"):
                    row.meta["company"] = profile["company"]
                if profile.get("website"):
                    row.meta["website"] = profile["website"]

            from_reactions = 0
            reactions_checked = 0
            if self._members and not complete:
                if iterated >= scan:
                    # История длиннее, чем мы прочитали: авторы старых сообщений не учтены.
                    self.notes.append(
                        f"«{title}»: просмотрено {iterated} сообщений, а история чата длиннее — "
                        "авторы старых сообщений не учтены. Увеличьте лимит сообщений "
                        "или CH_TG_MEMBERS_SCAN."
                    )
                extra, reactions_checked = await self._reaction_users(entity, reacted, polls)
                for user in extra:
                    key = str(getattr(user, "id", "") or "")
                    if key and key not in members:
                        members[key] = user
                        from_reactions += 1

            # Глобальный поиск: когда список участников недоступен, людей ищем
            # в других публичных чатах, где упоминается бренд.
            search_stats: dict[str, int] = {}
            related_stats: dict[str, int] = {}
            if self._members and not complete and self._global_search:
                queries = self._search_queries(title, username, about)
                queries = queries[: self._search_query_limit]
                if queries:
                    related: list[dict] = []
                    search_stats = await self._scan_global_search(
                        username,
                        title=title,
                        queries=queries,
                        pages=self._global_search_pages,
                        rows=rows,
                        members=members,
                        related=related,
                    )
                    self._set_progress("глобальный поиск", members, rows)
                    if search_stats.get("people"):
                        self.notes.append(
                            f"«{title}»: глобальный поиск «{'», «'.join(queries)}» — "
                            f"{search_stats.get('messages', 0)} сообщений из "
                            f"{search_stats.get('chats', 0)} чатов, найдено людей "
                            f"{search_stats.get('people', 0)} "
                            f"(с публичным @username {search_stats.get('with_username', 0)}). "
                            "Берём только людей из публичных групп и каналов — "
                            "личные диалоги не читаются."
                        )
                    # Связанные группы: участники и авторы сообщений о бренде.
                    if related and self._related_chats:
                        self._set_progress("связанные группы", members, rows)
                        related_stats = await self._scan_related_chats(
                            username,
                            related=related,
                            queries=queries,
                            members=members,
                            target_id=int(getattr(entity, "id", 0) or 0),
                        )
                        self._set_progress("связанные группы", members, rows)
                        if related_stats.get("people"):
                            self.notes.append(
                                f"«{title}»: обход {related_stats.get('chats', 0)} связанных групп, "
                                f"где обсуждают бренд, — добавлено людей "
                                f"{related_stats.get('people', 0)} "
                                f"(из сообщений о бренде {related_stats.get('from_messages', 0)}, "
                                f"из активных участников {related_stats.get('from_recent', 0)}, "
                                f"из списка участников {related_stats.get('from_members', 0)}). "
                                "Это публичные финансовые чаты: там люди, которым тема близка. "
                                "В выгрузке видно, где найден каждый контакт."
                            )
                        # Группы обсуждений связанных каналов: там пишут
                        # подписчики каналов про финансы.
                        self._set_progress("группы обсуждений смежных каналов", members, rows)
                        linked_stats = await self._scan_linked_groups_of_related(
                            related, members, queries, target=entity
                        )
                        self._set_progress("группы обсуждений смежных каналов", members, rows)
                        if linked_stats.get("people"):
                            source.meta = {
                                **dict(source.meta),
                                "members_from_linked_groups": linked_stats.get("people", 0),
                            }

            if self._members:
                for user in api_members:
                    api_key = str(getattr(user, "id", "") or "")
                    if api_key:
                        members.setdefault(api_key, user)
                if self._account_contacts_limit > 0:
                    from_account = await self._account_contacts(members)
                    if from_account:
                        source.meta = {
                            **dict(source.meta),
                            "members_from_account_contacts": from_account,
                        }
                member_bios: dict[str, str] = {}
                if self._bios_scan > 0:
                    member_bios = await self._member_bios(members, self._bios_scan)
                items = self._member_items(members, entity, username, member_bios)
                rows.extend(items)
                source.meta = {
                    **dict(source.meta),
                    "members_found": len(members),
                    "participants_count": participants_count,
                    "members_list_complete": complete,
                    "members_hidden": hidden,
                    "members_from_reactions": from_reactions,
                    "members_from_linked_chat": linked_members,
                    "members_from_global_search": search_stats.get("people", 0),
                    "members_from_related_chats": related_stats.get("people", 0),
                    "related_chats_scanned": related_stats.get("chats", 0),
                    "reactions_checked": reactions_checked,
                    "bios_read": len(member_bios),
                }
                self._note_members(
                    title=title,
                    chat_kind=source.meta.get("chat_kind", ""),
                    participants_count=participants_count,
                    api_total=api_total,
                    found=len(members),
                    with_contact=len(items),
                    hidden=hidden,
                    complete=complete,
                    from_reactions=from_reactions,
                    linked_members=linked_members,
                    from_search=search_stats.get("people", 0),
                )
            return bios + rows

        for item in self._run(_work()):  # type: ignore[misc]
            yield item

    async def _scan_messages(
        self,
        entity: object,
        username: str,
        *,
        limit: int,
        scan: int,
        rows: list[RawItem],
        members: dict[str, object],
        authors: dict[str, object],
        reacted: list[tuple[int, int]],
        polls: list[int],
        collect_reactions: bool,
        meta_extra: dict | None = None,
        id_prefix: str = "",
        posts: list[int] | None = None,
    ) -> int:
        """Прочитать сообщения чата.

        Собирает авторов (включая авторов пересланных сообщений), сообщения с
        реакциями и текстовые элементы, из которых парсер берёт контакты.
        Возвращает число просмотренных сообщений.
        """
        extra = dict(meta_extra or {})
        produced = 0
        iterated = 0
        async for message in self._iter_messages_safe(entity, limit=scan):
            iterated += 1
            for human in (getattr(message, "sender", None), _forward_sender(message)):
                if human is not None and self._is_human(human):
                    key = str(getattr(human, "id", "") or "")
                    if key:
                        members.setdefault(key, human)
            if posts is not None and not getattr(message, "reply_to", None):
                # Посты канала: по их id потом читаем треды комментариев —
                # старые комментарии не попадают в общий обход группы.
                posts.append(int(getattr(message, "id", 0) or 0))
            if collect_reactions:
                # Реакции и голоса — ещё один источник участников, которые
                # сами в чат не писали.
                self._collect_reactions(message, reacted, polls)
            if produced >= limit or not message.message:
                continue
            produced += 1
            sender = getattr(message, "sender", None)
            author_username = ""
            author_id = ""
            if sender is not None and not getattr(sender, "bot", False):
                author_username = str(getattr(sender, "username", "") or "")
                author_id = str(getattr(sender, "id", "") or "")
            rows.append(
                RawItem(
                    platform=self.platform,
                    source_key=username,
                    external_id=f"{id_prefix}{message.id}",
                    text=message.message,
                    kind="message",
                    url=self._message_url(username, message.id),
                    author=_display_name(message),
                    author_id=author_id,
                    published_at=message.date.isoformat() if message.date else "",
                    meta={
                        "backend": "mtproto",
                        "entity": type(entity).__name__,
                        "author_username": author_username,
                        "author_id": author_id,
                        **extra,
                    },
                )
            )
            # Профиль смотрим только у тех авторов, в чьих сообщениях есть контакты.
            if (
                sender is not None
                and author_id
                and author_id not in authors
                and len(authors) < 12
                and _CONTACTISH.search(message.message)
            ):
                authors[author_id] = sender
        return iterated

    async def _scan_linked_chat(
        self,
        linked_chat_id: int,
        username: str,
        *,
        limit: int,
        scan: int,
        rows: list[RawItem],
        members: dict[str, object],
        reacted: list[tuple[int, int]],
        polls: list[int],
        posts: list[int] | None = None,
    ) -> int:
        """Собрать людей и комментарии из привязанной группы канала.

        У канала-рассылки посты идут от имени канала, а комментарии и люди —
        в привязанной группе. Без неё Telegram не отдаёт ни подписчиков, ни
        авторов.

        В группе берём четыре источника:
        1. сообщения и комментарии — общий обход группы;
        2. список участников группы — вступившие подписчики (самый объёмный
           источник: Telegram отдаёт его целиком, если список не скрыт);
        3. авторы свежих сообщений — активные участники;
        4. комментарии под конкретные посты канала: общий обход идёт от свежих
           сообщений, и комментарии под старыми постами в него не попадают.
        """
        from telethon.tl import types  # type: ignore import-not-found

        try:
            linked = await self._client.get_entity(linked_chat_id)
        except Exception as exc:  # noqa: BLE001 - группа может быть недоступна
            logger.info("Привязанная группа %s недоступна: %s", linked_chat_id, exc)
            return 0
        if isinstance(linked, types.Channel) and linked.broadcast:
            # Привязанный канал, а не группа: людей он не добавит.
            return 0
        title = self._entity_title(linked, "")
        handle = str(getattr(linked, "username", "") or "").strip().lstrip("@")
        url = self._chat_url(handle) if handle else ""
        before = len(members)
        await self._scan_messages(
            linked,
            username,
            limit=limit,
            scan=scan,
            rows=rows,
            members=members,
            authors={},
            reacted=reacted,
            polls=polls,
            collect_reactions=True,
            meta_extra={"linked_chat": True},
            id_prefix="linked:",
        )
        from_messages = len(members) - before

        # Участники группы: вступившие подписчики канала. Это самый объёмный
        # источник — Telegram отдаёт список целиком, если он не скрыт.
        before = len(members)
        from_list = await self._scan_chat_members(
            linked, members, title, url, limit=self._linked_members
        )
        # Активные участники: авторы свежих сообщений группы.
        before = len(members)
        await self._scan_chat_recent(linked, members, title, url)
        from_recent = len(members) - before
        # Комментарии под старые посты канала: общий обход идёт от свежих
        # сообщений, и комментарии под старыми постами в него не попадают.
        from_threads = await self._scan_comment_threads(
            linked, posts or [], members, title, url
        )

        found = from_messages + from_list + from_recent + from_threads
        if found:
            self.notes.append(
                f"«{title}»: привязанная группа канала — найдено {found} человек "
                f"(сообщения {from_messages}, список участников {from_list}, "
                f"активные участники {from_recent}, комментарии под постами "
                f"{from_threads})."
            )
        return found

    async def _scan_comment_threads(
        self,
        linked: object,
        posts: list[int],
        members: dict[str, object],
        title: str,
        url: str = "",
        deadline: float | None = None,
    ) -> int:
        """Комментарии под постами канала — по одному треду на пост.

        Общий обход группы читает сообщения от свежих к старым, поэтому
        комментарии под старыми постами в него не попадают, а это самые
        активные подписчики. Читая тред каждого поста отдельно, мы берём их
        всех — и старые, и новые.
        """
        from telethon import errors  # type: ignore import-not-found

        added = 0
        if not posts or self._comment_threads <= 0:
            return 0
        ids = [pid for pid in posts if pid]
        if len(ids) > self._comment_threads:
            # Посты идут от свежих к старым. Берём их через равные шаги по всей
            # истории: так в обход попадают и старые посты, чьи комментарии
            # давно вытеснены из общего списка группы.
            step = len(ids) / float(self._comment_threads)
            ids = [ids[int(index * step)] for index in range(self._comment_threads)]
        deadline = deadline or (time.monotonic() + COMMENT_THREAD_SECONDS)
        for post_id in ids:
            if not post_id or time.monotonic() >= deadline:
                break
            try:
                async for message in self._iter_messages_safe(
                    linked, reply_to=post_id, limit=COMMENT_THREAD_LIMIT
                ):
                    sender = getattr(message, "sender", None)
                    if sender is None or not self._is_human(sender):
                        continue
                    key = str(getattr(sender, "id", "") or "")
                    if not key or key in members:
                        continue
                    members[key] = sender
                    self._origin.setdefault(key, title)
                    if url:
                        self._origin_url.setdefault(key, url)
                    added += 1
            except errors.FloodWaitError as exc:
                if await self._flood_pause(exc):
                    continue
                self.notes.append(
                    f"Telegram попросил подождать {getattr(exc, 'seconds', 0)} с — "
                    "комментарии под постами прочитаны не полностью"
                )
                break
            except Exception as exc:  # noqa: BLE001 - тред может быть недоступен
                logger.info("Тред поста %s недоступен: %s", post_id, exc)
                break
        return added

    @classmethod
    def _search_queries(cls, title: str, username: str, about: str = "") -> list[str]:
        """Запросы для глобального поиска: название канала, адрес и бренд из описания.

        Кроме названия канала полезны слова из его описания — например,
        «Freedom Finance Global» и тикер «FRHC»: по ним в чатах находят
        людей, которые пишут о компании.
        """
        queries: list[str] = []

        def add(text: str) -> None:
            text = " ".join(str(text).split())
            if len(text) < 3:
                return
            if text.lower() not in {query.lower() for query in queries}:
                queries.append(text)

        words = [
            word
            for word in re.findall(r"[0-9A-Za-zА-Яа-яЁё]{3,}", title or "")
            if word.lower() not in _SEARCH_STOP_WORDS
        ]
        if words:
            add(" ".join(words[:4]))
        handle = (username or "").strip().lstrip("@").split("/")[0]
        if handle:
            add(handle)
        for phrase in cls._brand_phrases(about or ""):
            add(phrase)
        # Русская транслитерация бренда: в русскоязычных чатах люди пишут
        # «ФРЕДОМ ФИНАНС» — и там совсем другая аудитория.
        for source in (" ".join(words[:3]), " ".join(words[:2])):
            if not source:
                continue
            add(cls._translit(source))
        return queries

    @staticmethod
    def _translit(text: str) -> str:
        """Русское написание бренда: FREEDOM FINANCE -> ФРЕДОМ ФИНАНС.

        Известные слова берём из словаря, остальные — пословно по буквам.
        """
        words = []
        for word in text.split():
            key = word.lower().strip(".,:;!?()[]«»\"'")
            if not key:
                continue
            if key in _BRAND_WORDS_RU:
                words.append(_BRAND_WORDS_RU[key])
                continue
            words.append(
                "".join(_LATIN_TO_CYRILLIC.get(char, char) for char in key).upper()
            )
        return " ".join(words).upper()

    @staticmethod
    def _brand_phrases(about: str) -> list[str]:
        """Названия и тикеры из описания канала: «Freedom Finance Global», «FRHC»."""
        phrases: list[str] = []
        for match in re.finditer(
            r"\b([A-ZА-ЯЁ][a-zа-яё]{2,}(?:\s+[A-ZА-ЯЁ][a-zа-яё]{2,}){0,2})\b", about
        ):
            words = [
                word
                for word in match.group(1).split()
                if word.lower() not in _BRAND_STOP_WORDS
            ]
            if len(words) >= 2:
                phrases.append(" ".join(words))
        for match in re.finditer(
            r"\(\s*(?:NASDAQ|NYSE|LSE|MOEX|IMOEX|LSE)\s*:\s*([A-Z]{2,6})\s*\)", about
        ):
            phrases.append(match.group(1))
        return phrases

    @staticmethod
    def _message_user_ids(message: object) -> set[int]:
        """Id людей, которых сообщение связывает с чатом.

        Это автор сообщения, автор пересланного сообщения и те, кого
        упомянули в тексте.
        """
        from telethon.tl import types  # type: ignore import-not-found

        ids: set[int] = set()
        from_id = getattr(message, "from_id", None)
        if isinstance(from_id, types.PeerUser):
            ids.add(int(getattr(from_id, "user_id", 0) or 0))
        forwarded = getattr(message, "fwd_from", None)
        forward_id = getattr(forwarded, "from_id", None)
        if isinstance(forward_id, types.PeerUser):
            ids.add(int(getattr(forward_id, "user_id", 0) or 0))
        for entity in getattr(message, "entities", None) or []:
            user = getattr(entity, "user", None)
            if user is not None:
                ids.add(int(getattr(user, "id", 0) or 0))
        ids.discard(0)
        return ids

    async def _account_contacts(self, members: dict[str, object]) -> int:
        """Контакты из списка контактов самого аккаунта.

        Это отдельная группа людей — не подписчики канала, а те, кого
        владелец аккаунта сохранил у себя. Включается только вручную
        (CH_TG_ACCOUNT_CONTACTS), потому что в счёт покрытия канала они не
        относятся. Зато у них есть телефоны — их Telegram отдаёт.
        """
        from telethon import errors  # type: ignore import-not-found
        from telethon.tl import functions  # type: ignore import-not-found

        added = 0
        if self._account_contacts_limit <= 0:
            return 0
        try:
            result = await self._client(
                functions.contacts.GetContactsRequest(hash=0)
            )
        except errors.FloodWaitError as exc:
            if await self._flood_pause(exc):
                return await self._account_contacts(members)
            return 0
        except Exception as exc:  # noqa: BLE001 - список может быть недоступен
            logger.info("Список контактов аккаунта недоступен: %s", exc)
            return 0
        for user in getattr(result, "users", None) or []:
            if not self._is_human(user):
                continue
            key = str(getattr(user, "id", "") or "")
            if not key or key in members:
                continue
            members[key] = user
            self._origin.setdefault(key, "Контакты аккаунта")
            added += 1
            if added >= self._account_contacts_limit:
                break
        return added

    async def _scan_global_search(
        self,
        username: str,
        *,
        title: str,
        queries: list[str],
        pages: int,
        rows: list[RawItem],
        members: dict[str, object],
        related: list[dict] | None = None,
    ) -> dict[str, int]:
        """Люди из глобального поиска Telegram.

        Когда список участников недоступен (канал-рассылка), Telegram не
        отдаёт подписчиков. Но люди, которые пишут о бренде в других чатах, —
        тоже лиды: их авторов видно в результатах глобального поиска.

        Берём только авторов сообщений из публичных групп и каналов: личные
        диалоги и закрытые группы не трогаем.
        """
        from telethon import errors  # type: ignore import-not-found
        from telethon.tl import functions, types  # type: ignore import-not-found

        stats = {"messages": 0, "chats": 0, "people": 0, "with_username": 0, "items": 0}
        chats_seen: set[str] = set()
        related_ids: set[int] = set()
        # Сколько упоминаний бренда нашли в каждом чате: по этому числу
        # ранжируем чаты, не тратя запросы на карточки всех подряд.
        chat_hits: dict[int, int] = {}
        deadline = time.monotonic() + GLOBAL_SEARCH_SECONDS

        for query in queries:
            offset_rate = 0
            offset_id = 0
            offset_peer = types.InputPeerEmpty()
            for _ in range(max(1, pages)):
                if time.monotonic() >= deadline:
                    break
                try:
                    result = await self._client(
                        functions.messages.SearchGlobalRequest(
                            q=query,
                            filter=types.InputMessagesFilterEmpty(),
                            min_date=0,
                            max_date=0,
                            offset_rate=offset_rate,
                            offset_peer=offset_peer,
                            offset_id=offset_id,
                            limit=100,
                        )
                    )
                except errors.FloodWaitError as exc:
                    if await self._flood_pause(exc):
                        continue
                    self.notes.append(
                        f"Telegram попросил подождать {getattr(exc, 'seconds', 0)} с — "
                        "глобальный поиск прочитан не полностью"
                    )
                    return stats
                except Exception as exc:  # noqa: BLE001 - поиск не обязателен
                    logger.info("Глобальный поиск «%s» недоступен: %s", query, exc)
                    break

                messages = list(getattr(result, "messages", None) or [])
                if not messages:
                    break
                stats["messages"] += len(messages)
                users = {
                    int(getattr(user, "id", 0) or 0): user
                    for user in (getattr(result, "users", None) or [])
                }
                chats = {
                    int(getattr(chat, "id", 0) or 0): chat
                    for chat in (getattr(result, "chats", None) or [])
                }

                # Копируем найденные чаты: по ним потом обойдём группы и
                # заберём их участников — в канале-рассылке людей не видно.
                if related is not None:
                    for chat in chats.values():
                        chat_id = int(getattr(chat, "id", 0) or 0)
                        if not chat_id or chat_id in related_ids:
                            continue
                        related_ids.add(chat_id)
                        related.append(
                            {
                                "obj": chat,
                                "id": chat_id,
                                "title": str(getattr(chat, "title", "") or ""),
                                "username": str(getattr(chat, "username", "") or ""),
                                "broadcast": bool(getattr(chat, "broadcast", False)),
                                "megagroup": bool(getattr(chat, "megagroup", False)),
                                "participants": 0,
                                "linked": 0,
                                "hits": 0,
                            }
                        )

                # Разделяем людей по источнику: в публичных чатах и в личных
                # диалогах. Из личных диалогов не берём ничего.
                public_ids: set[int] = set()
                private_ids: set[int] = set()
                for message in messages:
                    peer = getattr(message, "peer_id", None)
                    if isinstance(peer, types.PeerChannel):
                        chat = chats.get(int(getattr(peer, "channel_id", 0) or 0))
                        if chat is None:
                            continue
                        chats_seen.add(str(getattr(chat, "id", "")))
                        public_ids.update(self._message_user_ids(message))
                        # Считаем упоминания бренда в чате: это бесплатный
                        # признак релевантности для отбора чатов к обходу.
                        chat_id = int(getattr(chat, "id", 0) or 0)
                        if related is not None and chat_id:
                            chat_hits[chat_id] = chat_hits.get(chat_id, 0) + 1
                    elif isinstance(peer, types.PeerUser):
                        private_ids.update(self._message_user_ids(message))

                # Telegram отдаёт в ответе и людей, которых упомянули или кому
                # отвечали, — их берём только если они из публичных чатов.
                for user_id, user in users.items():
                    if not self._is_human(user):
                        continue
                    if user_id in private_ids and user_id not in public_ids:
                        continue
                    key = str(getattr(user, "id", "") or "")
                    if not key or key in members:
                        continue
                    members[key] = user
                    stats["people"] += 1
                    if getattr(user, "username", ""):
                        stats["with_username"] += 1

                for message in messages:
                    peer = getattr(message, "peer_id", None)
                    if not isinstance(peer, types.PeerChannel):
                        # Личный диалог или закрытая группа — не берём.
                        continue
                    chat = chats.get(int(getattr(peer, "channel_id", 0) or 0))
                    if chat is None:
                        continue
                    # В сообщении могут быть телефон, почта или ссылка —
                    # такое сообщение тоже берём.
                    text = str(getattr(message, "message", "") or "")
                    if not text or not _CONTACTISH.search(text):
                        continue
                    author = ""
                    for user_id in self._message_user_ids(message):
                        user = users.get(user_id)
                        if user is not None:
                            author = str(getattr(user, "id", "") or "")
                            break
                    stats["items"] += 1
                    rows.append(
                        RawItem(
                            platform=self.platform,
                            source_key=username,
                            external_id=f"search:{getattr(chat, 'id', 0)}:{getattr(message, 'id', 0)}",
                            text=text,
                            kind="message",
                            url="",
                            author=_display_name(message),
                            author_id=author,
                            published_at="",
                            meta={
                                "backend": "mtproto",
                                "entity": "Channel",
                                "global_search": query,
                                "search_chat": str(getattr(chat, "title", "") or ""),
                                "search_chat_id": str(getattr(chat, "id", "") or ""),
                            },
                        )
                    )

                last = messages[-1]
                offset_id = int(getattr(last, "id", 0) or 0)
                offset_peer = getattr(last, "peer_id", types.InputPeerEmpty())
                offset_rate = int(getattr(result, "next_rate", offset_rate + 1))

        # Проставляем число упоминаний бренда каждому найденному чату.
        if related is not None:
            for item in related:
                item["hits"] = chat_hits.get(int(item.get("id") or 0), 0)

        stats["chats"] = len(chats_seen)
        return stats

    async def _scan_related_chats(
        self,
        username: str,
        *,
        related: list[dict],
        queries: list[str],
        members: dict[str, object],
        target_id: int,
    ) -> dict[str, int]:
        """Обход связанных групп: участники и авторы сообщений о бренде.

        Глобальный поиск находит чаты, где упоминают бренд. В группе Telegram
        показывает список участников — там десятки тысяч контактов, которых
        нет в канале-рассылке. Авторы сообщений в этих чатах — самые горячие
        лиды: они пишут о бренде сами.

        Источники, которые пользователь исключил в Mini App, не трогаем.
        """
        stats = {
            "chats": 0,
            "people": 0,
            "from_members": 0,
            "from_messages": 0,
            "from_recent": 0,
            "from_reactions": 0,
            "with_username": 0,
            "skipped": 0,
        }
        if not related or not self._related_chats or self._related_chats_max <= 0:
            return stats

        excluded = self._excluded_slugs()
        deadline = time.monotonic() + self._related_seconds
        self._related_deadline = deadline
        self._chat_reaction_deadline = time.monotonic() + CHAT_REACTION_SECONDS
        candidates = await self._related_candidates(related, excluded, target_id)

        for item in candidates[: self._related_chats_max]:
            if time.monotonic() >= deadline or self._time_left() <= 0:
                break
            chat = item["obj"]
            title = item["title"] or item["username"] or "связанный чат"
            handle = str(getattr(chat, "username", "") or "").strip().lstrip("@")
            url = self._chat_url(handle) if handle else ""
            # 1. Авторы сообщений о бренде внутри чата — самые ценные.
            before = len(members)
            await self._scan_chat_authors(chat, queries, members, title, url)
            stats["from_messages"] += len(members) - before
            # 2. Активные участники: авторы свежих сообщений группы.
            before = len(members)
            reacted_ids: list[tuple[int, int]] = []
            await self._scan_chat_recent(chat, members, title, url, reacted=reacted_ids)
            stats["from_recent"] += len(members) - before
            # 3. Реакторы: поставили реакцию, но не написали ни слова.
            before = len(members)
            try:
                await self._chat_reaction_users(chat, reacted_ids, members, title, url)
            except Exception as exc:  # noqa: BLE001 - один источник не важен
                logger.info("Реакции в чате «%s» недоступны: %s", title, exc)
            stats["from_reactions"] += len(members) - before
            # 4. Участники группы — объём контактов.
            before = len(members)
            await self._scan_chat_members(
                chat, members, title, url, hidden=bool(item.get("hidden"))
            )
            stats["from_members"] += len(members) - before
            stats["chats"] += 1

        stats["people"] = (
            stats["from_messages"]
            + stats["from_recent"]
            + stats["from_reactions"]
            + stats["from_members"]
        )
        stats["with_username"] = sum(
            1
            for user in members.values()
            if str(getattr(user, "username", "") or "").strip()
        )
        return stats

    async def _channel_recommendations(self, entity: object) -> list[object]:
        """Похожие каналы, которые Telegram предлагает самому каналу.

        Для канала-рассылки это ещё один способ добраться до подписчиков:
        у смежных финансовых каналов есть группы обсуждений, а в них пишут
        люди с той же тематикой.
        """
        from telethon import errors  # type: ignore import-not-found
        from telethon.tl import functions  # type: ignore import-not-found

        if not self._recommendations:
            return []
        try:
            result = await self._client(
                functions.channels.GetChannelRecommendationsRequest(channel=entity)
            )
        except errors.FloodWaitError as exc:
            if await self._flood_pause(exc):
                return await self._channel_recommendations(entity)
            return []
        except Exception as exc:  # noqa: BLE001 - рекомендации не обязательны
            logger.info("Рекомендации каналов недоступны: %s", exc)
            return []
        chats = list(getattr(result, "chats", None) or [])
        return chats[: self._recommendations]

    async def _scan_linked_groups_of_related(
        self,
        related: list[dict],
        members: dict[str, object],
        queries: list[str],
        target: object = None,
    ) -> dict[str, int]:
        """Группы обсуждений связанных каналов.

        Глобальный поиск находит десятки каналов про финансы, но их списки
        подписчиков закрыты. У каждого такого канала есть группа обсуждений —
        вот там люди пишут и комментируют посты. Там же открыт список участников
        у части групп. Это второй по объёму источник после связанных мегагрупп.
        """
        from telethon.tl import types  # type: ignore import-not-found

        stats = {
            "channels": 0,
            "groups": 0,
            "people": 0,
            "from_messages": 0,
            "from_members": 0,
            "from_reactions": 0,
            "from_comments": 0,
        }
        if not self._linked_groups:
            return stats

        # Своя временная рамка: обход связанных групп уже израсходовал часть
        # бюджета, а группы обсуждений — отдельный источник людей.
        deadline = time.monotonic() + self._related_seconds
        self._related_deadline = deadline
        self._chat_reaction_deadline = time.monotonic() + CHAT_REACTION_SECONDS

        # Привязанная группа указана в карточке канала. Карточки запрашиваем
        # только у самых релевантных каналов: каждый запрос может обернуться
        # флуд-паузой в полминуты.
        channels = [item for item in related or [] if item.get("broadcast")]
        channels.sort(key=lambda entry: -int(entry.get("hits") or 0))
        # Рекомендации Telegram: похожие финансовые каналы с большими
        # аудиториями — у них тоже есть группы обсуждений.
        for chat in await self._channel_recommendations(target):
            channels.append(
                {
                    "obj": chat,
                    "id": int(getattr(chat, "id", 0) or 0),
                    "title": str(getattr(chat, "title", "") or ""),
                    "username": str(getattr(chat, "username", "") or ""),
                    "broadcast": True,
                    "megagroup": False,
                    "participants": 0,
                    "linked": 0,
                    "hits": 0,
                }
            )
        if not channels:
            return stats
        cards = await self._full_chats(channels[: self._related_cards])
        groups: list[tuple[dict, int]] = []
        for item in channels:
            card = cards.get(int(item.get("id") or 0))
            if card is None:
                continue
            linked_id = int(getattr(card, "linked_chat_id", 0) or 0)
            if not linked_id:
                continue
            groups.append((item, linked_id))
            stats["channels"] += 1
        if not groups:
            return stats

        for item, linked_id in groups[: self._linked_groups]:
            if self._time_left() <= 0:
                break
            title = str(item.get("title") or "")
            try:
                linked = await self._client.get_entity(linked_id)
            except Exception as exc:  # noqa: BLE001 - группа может быть недоступна
                logger.info("Группа обсуждения %s недоступна: %s", linked_id, exc)
                continue
            if isinstance(linked, types.Channel) and linked.broadcast:
                continue
            group_title = self._entity_title(linked, "") or title
            handle = str(getattr(linked, "username", "") or "").strip().lstrip("@")
            url = self._chat_url(handle) if handle else ""
            before = len(members)
            # Активные участники: авторы свежих сообщений группы.
            reacted_ids: list[tuple[int, int]] = []
            await self._scan_chat_recent(linked, members, group_title, url, reacted=reacted_ids)
            from_recent = len(members) - before
            # Реакторы под постами в группе обсуждения.
            before = len(members)
            try:
                await self._chat_reaction_users(linked, reacted_ids, members, group_title, url)
            except Exception as exc:  # noqa: BLE001 - один источник не важен
                logger.info("Реакции в группе «%s» недоступны: %s", group_title, exc)
            from_reactions = len(members) - before
            # Список участников группы: открыт у части групп.
            before = len(members)
            await self._scan_chat_members(
                linked, members, group_title, url, limit=self._related_members
            )
            from_list = len(members) - before
            stats["groups"] += 1
            stats["from_messages"] += from_recent
            stats["from_reactions"] += from_reactions
            stats["from_members"] += from_list

        # Комментарии под постами смежных каналов: комментатор — подписчик.
        before = len(members)
        try:
            stats["from_comments"] = await self._scan_related_comment_threads(groups, members)
        except Exception as exc:  # noqa: BLE001 - один источник не важен
            logger.info("Комментарии под постами смежных каналов недоступны: %s", exc)
            stats["from_comments"] = 0
        added_comments = len(members) - before

        stats["people"] = (
            stats["from_messages"]
            + stats["from_reactions"]
            + stats["from_members"]
            + added_comments
        )
        if stats["people"]:
            self.notes.append(
                f"Группы обсуждений связанных каналов: обойдено {stats['groups']} групп "
                f"из {stats['channels']} каналов — найдено {stats['people']} человек "
                f"(из сообщений {stats['from_messages']}, из реакций {stats['from_reactions']}, "
                f"из списка участников {stats['from_members']}, "
                f"из комментариев {stats['from_comments']})."
            )
        return stats

    async def _scan_related_comment_threads(
        self,
        groups: list[tuple[dict, int]],
        members: dict[str, object],
    ) -> int:
        """Комментарии под постами смежных каналов.

        Комментатор под постом финансового канала — его подписчик: он читает
        канал и отвечает. Таких людей нет ни в списках участников групп
        обсуждений, ни среди авторов сообщений.
        """
        added = 0
        if not groups or self._related_comments <= 0:
            return 0
        deadline = time.monotonic() + COMMENT_THREAD_SECONDS
        for item, linked_id in groups[: self._related_comments]:
            if time.monotonic() >= deadline or self._time_left() <= 0:
                break
            channel = item.get("obj")
            title = str(item.get("title") or "")
            posts: list[int] = []
            try:
                async for message in self._iter_messages_safe(
                    channel, limit=RELATED_COMMENT_POSTS * 3
                ):
                    message_id = int(getattr(message, "id", 0) or 0)
                    if message_id:
                        posts.append(message_id)
                    if len(posts) >= RELATED_COMMENT_POSTS * 3:
                        break
            except Exception as exc:  # noqa: BLE001 - посты могут быть недоступны
                logger.info("Посты канала «%s» недоступны: %s", title, exc)
                continue
            if not posts:
                continue
            try:
                linked = await self._client.get_entity(linked_id)
            except Exception as exc:  # noqa: BLE001 - группа может быть недоступна
                logger.info("Группа обсуждения %s недоступна: %s", linked_id, exc)
                continue
            group_title = self._entity_title(linked, "") or title
            handle = str(getattr(linked, "username", "") or "").strip().lstrip("@")
            url = self._chat_url(handle) if handle else ""
            # Посты идут от свежих к старым — берём их через равные шаги,
            # чтобы в обход попали и старые посты.
            step = len(posts) / float(RELATED_COMMENT_POSTS)
            ids = [posts[int(index * step)] for index in range(RELATED_COMMENT_POSTS)]
            before = len(members)
            await self._scan_comment_threads(
                linked, ids, members, group_title, url, deadline=deadline
            )
            added += len(members) - before
        return added

    async def _related_candidates(
        self,
        related: list[dict],
        excluded: set[str],
        target_id: int,
    ) -> list[dict]:
        """Отбираем группы для обхода: с участниками, без исключённых.

        Карточку чата (счётчик участников и привязанная группа) приходится
        спрашивать отдельно: пакетный getChannels счётчиков не отдаёт. Запрос
        на каждый чат — это флуд-паузы по 20-30 секунд, поэтому сперва
        отбираем чаты по числу найденных упоминаний бренда (это уже известно
        из глобального поиска) и только потом спрашиваем их карточки.
        """
        candidates: list[dict] = []
        for item in related:
            chat = item["obj"]
            chat_id = int(item.get("id") or 0)
            if not chat_id or chat_id == target_id:
                continue
            handle = str(item.get("username") or "").strip().lstrip("@").lower()
            if handle and handle in excluded:
                continue
            if item.get("broadcast"):
                # У канала-рассылки нет списка участников — берём только
                # привязанную группу, если она есть.
                continue
            candidates.append(item)

        # Сначала чаты, где бренд упоминается чаще всего: так карточки
        # запрашиваются у самых релевантных групп, а не у всех подряд.
        candidates.sort(key=lambda entry: -int(entry.get("hits") or 0))
        cards = await self._full_chats(candidates[: self._related_cards])

        result: list[dict] = []
        for item in candidates:
            chat_id = int(item.get("id") or 0)
            card = cards.get(chat_id)
            if card is None:
                continue
            participants = int(getattr(card, "participants_count", 0) or 0)
            if participants < 20:
                continue
            item["participants"] = participants
            # Скрыт ли список участников: в таких группах поиск по букве
            # бесполезен и только тратит запросы.
            item["hidden"] = bool(getattr(card, "participants_hidden", False))
            result.append(item)
        result.sort(key=lambda entry: -int(entry.get("participants") or 0))
        return result

    async def _full_chats(self, items: list[dict]) -> dict[int, object]:
        """Полные карточки чатов: счётчик участников и привязанная группа.

        Запрашиваем по одному, но не больше лимита: каждый такой запрос
        может упереться в флуд-паузу Telegram, а лишние карточки нам не нужны.
        """
        from telethon import errors  # type: ignore import-not-found
        from telethon.tl import functions  # type: ignore import-not-found

        cards: dict[int, object] = {}
        for item in items:
            chat = item["obj"]
            chat_id = int(item.get("id") or 0)
            if not chat_id:
                continue
            try:
                result = await self._client(
                    functions.channels.GetFullChannelRequest(channel=chat)
                )
            except errors.FloodWaitError as exc:
                if await self._flood_pause(exc):
                    try:
                        result = await self._client(
                            functions.channels.GetFullChannelRequest(channel=chat)
                        )
                    except Exception as inner:  # noqa: BLE001 - карточка не обязательна
                        logger.info("Карточка чата %s недоступна: %s", chat_id, inner)
                        continue
                else:
                    self.notes.append(
                        f"Telegram попросил подождать {getattr(exc, 'seconds', 0)} с — "
                        "карточки связанных чатов собраны не полностью"
                    )
                    break
            except Exception as exc:  # noqa: BLE001 - карточка может быть недоступна
                logger.info("Карточка чата %s недоступна: %s", chat_id, exc)
                continue
            full_chat = getattr(result, "full_chat", result)
            if full_chat is not None:
                cards[chat_id] = full_chat
        return cards
    async def _scan_chat_authors(
        self,
        chat: object,
        queries: list[str],
        members: dict[str, object],
        title: str,
        url: str = "",
    ) -> int:
        """Авторы сообщений о бренде внутри чата.

        Ищем по запросам бренда внутри самого чата: так находятся люди,
        которые писали о компании, а не все подписчики.
        """
        from telethon import errors  # type: ignore import-not-found
        from telethon.tl import functions, types  # type: ignore import-not-found

        added = 0
        try:
            peer = await self._client.get_input_entity(chat)
        except Exception as exc:  # noqa: BLE001 - чат может быть недоступен
            logger.info("Чат %s недоступен: %s", title, exc)
            return 0

        for query in queries[:2]:
            offset_id = 0
            for _ in range(RELATED_CHAT_PAGES):
                try:
                    result = await self._client(
                        functions.messages.SearchRequest(
                            peer=peer,
                            q=query,
                            filter=types.InputMessagesFilterEmpty(),
                            min_date=None,
                            max_date=None,
                            offset_id=offset_id,
                            add_offset=0,
                            limit=100,
                            max_id=0,
                            min_id=0,
                            hash=0,
                        )
                    )
                except errors.FloodWaitError as exc:
                    if await self._flood_pause(exc):
                        continue
                    self.notes.append(
                        f"Telegram попросил подождать {getattr(exc, 'seconds', 0)} с — "
                        f"чаты «{title}» прочитаны не полностью"
                    )
                    return added
                except Exception as exc:  # noqa: BLE001 - поиск не обязателен
                    logger.info("Поиск в чате «%s» недоступен: %s", title, exc)
                    break

                messages = list(getattr(result, "messages", None) or [])
                if not messages:
                    break
                users = {
                    int(getattr(user, "id", 0) or 0): user
                    for user in (getattr(result, "users", None) or [])
                }
                for message in messages:
                    for user_id in self._message_user_ids(message):
                        user = users.get(user_id)
                        if user is None or not self._is_human(user):
                            continue
                        key = str(user_id)
                        if key in members:
                            continue
                        members[key] = user
                        self._origin.setdefault(key, title)
                        if url:
                            self._origin_url.setdefault(key, url)
                        added += 1
                last = messages[-1]
                offset_id = int(getattr(last, "id", 0) or 0)
        return added

    async def _fetch_participants(self, chat: object, limit: int) -> list[object]:
        """Список участников постранично — с пережиданием флуд-пауз.

        Обычный get_participants на флуд-ошибке отдаёт пустой список, и
        мимоходом теряются тысячи контактов. Поэтому читаем список сами:
        страницами по сто человек, паузу пережидаем и продолжаем с того же
        места.
        """
        from telethon import errors  # type: ignore import-not-found
        from telethon.tl import functions, types  # type: ignore import-not-found

        users: list[object] = []
        try:
            peer = await self._client.get_input_entity(chat)
        except Exception as exc:  # noqa: BLE001 - чат может быть недоступен
            logger.info("Список участников недоступен: %s", exc)
            return []
        offset = 0
        deadline = time.monotonic() + getattr(self, "_participants_seconds", PARTICIPANTS_SECONDS)
        while offset < limit and time.monotonic() < deadline:
            try:
                result = await self._client(
                    functions.channels.GetParticipantsRequest(
                        channel=peer,
                        filter=types.ChannelParticipantsSearch(q=""),
                        offset=offset,
                        limit=100,
                        hash=0,
                    )
                )
            except errors.FloodWaitError as exc:
                if await self._flood_pause(exc):
                    continue
                self.notes.append(
                    f"Telegram попросил подождать {getattr(exc, 'seconds', 0)} с — "
                    "список участников собран не полностью"
                )
                break
            except Exception as exc:  # noqa: BLE001 - список может быть скрыт
                logger.info("Список участников недоступен: %s", exc)
                break
            batch = list(getattr(result, "users", None) or [])
            if not batch:
                break
            users.extend(batch)
            participants = list(getattr(result, "participants", None) or [])
            offset += len(participants) or len(batch)
        return users

    async def _scan_chat_members(
        self,
        chat: object,
        members: dict[str, object],
        title: str,
        url: str = "",
        limit: int | None = None,
        hidden: bool = False,
    ) -> int:
        """Участники группы: список тех, кто в ней состоит.

        Telegram отдаёт его целиком — это самый объёмный источник контактов,
        когда цель — канал-рассылка. Если список неполный (у части групп
        видны только те, у кого открыто имя), добираем остальных поиском
        по имени — по первой букве.

        В группах со скрытым списком поиск по букве не даёт ничего: Telegram
        отдаёт только администраторов. Там он не стоит ни одного запроса.
        """
        added = 0
        budget = self._related_members if limit is None else max(0, int(limit))
        if budget <= 0:
            return 0
        users = await self._fetch_participants(chat, budget)
        for user in users:
            if not self._is_human(user):
                continue
            key = str(getattr(user, "id", "") or "")
            if not key or key in members:
                continue
            members[key] = user
            self._origin.setdefault(key, title)
            if url:
                self._origin_url.setdefault(key, url)
            added += 1

        if added < budget and not hidden:
            added += await self._scan_members_by_prefix(
                chat, members, title, url, budget - added
            )
        return added

    def _time_left(self) -> float:
        """Сколько секунд осталось на обход связанных чатов."""
        deadline = getattr(self, "_related_deadline", 0.0)
        if not deadline:
            return 0.0
        return deadline - time.monotonic()

    async def _iter_messages_safe(
        self,
        entity: object,
        limit: int,
        **kwargs: object,
    ):
        """Обойти историю чата, пережидая паузы Telegram.

        Telethon рвёт итератор на паузе Telegram, и без перезапуска терялся
        весь обход: пауза в три секунды обрывала прогон целиком, а с ней —
        источник целиком. Здесь мы паузу пережидаем и продолжаем с последнего
        прочитанного сообщения, а не начинаем историю заново.
        """
        from telethon import errors  # type: ignore import-not-found

        remaining = int(limit)
        offset_id = int(kwargs.pop("offset_id", 0) or 0)
        restarts = 0
        while remaining > 0:
            call_kwargs = dict(kwargs)
            if offset_id:
                call_kwargs["offset_id"] = offset_id
            try:
                async for message in self._client.iter_messages(
                    entity, limit=remaining, **call_kwargs
                ):
                    offset_id = int(getattr(message, "id", 0) or 0)
                    remaining -= 1
                    yield message
                return
            except errors.FloodWaitError as exc:
                if restarts >= HISTORY_FLOOD_RESTARTS:
                    raise
                if not await self._flood_pause(exc):
                    raise
                restarts += 1
                logger.info(
                    "Пауза Telegram %s с — продолжаю историю с сообщения %s",
                    getattr(exc, "seconds", 0),
                    offset_id,
                )

    async def _flood_pause(self, exc: object) -> bool:
        """Переждать флуд-паузу Telegram, если хватает бюджета ожидания.

        Раньше любая флуд-ошибка считалась отказом: список участников бросали
        на середине, и прогон терял тысячи контактов. Теперь короткую паузу мы
        ждём и продолжаем с того же места — длинные ждать бессмысленно.
        """
        import asyncio  # noqa: PLC0415 - локальный импорт: нужен только здесь

        seconds = int(getattr(exc, "seconds", 0) or 0)
        max_wait = int(getattr(self, "_max_flood_wait", MAX_FLOOD_WAIT) or MAX_FLOOD_WAIT)
        if seconds <= 0 or seconds > max_wait:
            return False
        budget = int(getattr(self, "_flood_wait_budget", 0) or 0)
        spent = int(getattr(self, "_flood_wait_spent", 0) or 0)
        if budget - spent < seconds:
            return False
        self._flood_wait_spent = spent + seconds
        self.notes.append(
            f"Telegram попросил подождать {seconds} с — ждём и продолжаем сбор."
        )
        await asyncio.sleep(seconds)
        return True

    async def _scan_members_by_prefix(
        self,
        chat: object,
        members: dict[str, object],
        title: str,
        url: str,
        limit: int,
    ) -> int:
        """Добор участников поиском по имени: по первой букве имени.

        Список участников у больших групп отдаётся неполно, а поиск по имени
        добирает остальных: на каждую букву — до сотни человек за страницу.
        """

        from telethon import errors  # type: ignore import-not-found
        from telethon.tl import functions, types  # type: ignore import-not-found

        added = 0
        if limit <= 0:
            return 0
        requests = 0
        for prefix in _MEMBER_PREFIXES:
            if added >= limit or self._time_left() <= 0 or requests >= RELATED_PREFIX_REQUESTS:
                break
            offset = 0
            pages = 0
            while offset < limit - added and pages < RELATED_PREFIX_PAGES:
                if self._time_left() <= 0 or requests >= RELATED_PREFIX_REQUESTS:
                    return added
                try:
                    result = await self._client(
                        functions.channels.GetParticipantsRequest(
                            channel=chat,
                            filter=types.ChannelParticipantsSearch(q=prefix),
                            offset=offset,
                            limit=100,
                            hash=0,
                        )
                    )
                except errors.FloodWaitError as exc:
                    if await self._flood_pause(exc):
                        # Паузу переждали — повторяем тот же запрос.
                        continue
                    self.notes.append(
                        f"Telegram попросил подождать {getattr(exc, 'seconds', 0)} с — "
                        f"список участников «{title}» собран не полностью"
                    )
                    return added
                except Exception as exc:  # noqa: BLE001 - поиск не обязателен
                    logger.info("Поиск участников «%s» по «%s» недоступен: %s", title, prefix, exc)
                    break
                users = list(getattr(result, "users", None) or [])
                if not users:
                    break
                pages += 1
                requests += 1
                for user in users:
                    if not self._is_human(user):
                        continue
                    key = str(getattr(user, "id", "") or "")
                    if not key or key in members:
                        continue
                    members[key] = user
                    self._origin.setdefault(key, title)
                    if url:
                        self._origin_url.setdefault(key, url)
                    added += 1
                offset += len(users)
        return added

    async def _scan_chat_recent(
        self,
        chat: object,
        members: dict[str, object],
        title: str,
        url: str = "",
        reacted: list[tuple[int, int]] | None = None,
    ) -> int:
        """Авторы свежих сообщений группы.

        Это активные участники чата: те, кто пишет. Их номера и ники
        Telegram отдаёт чаще, чем у молчаливых участников.

        Попутно запоминаем сообщения с реакциями: их потом прочитаем
        списком — это отдельные люди, которые не пишут, а только голосуют.
        """
        from telethon import errors  # type: ignore import-not-found
        from telethon.tl import functions, types  # type: ignore import-not-found

        added = 0
        try:
            peer = await self._client.get_input_entity(chat)
        except Exception as exc:  # noqa: BLE001 - чат может быть недоступен
            logger.info("Чат %s недоступен: %s", title, exc)
            return 0
        offset_id = 0
        for _ in range(RELATED_CHAT_PAGES):
            try:
                result = await self._client(
                    functions.messages.SearchRequest(
                        peer=peer,
                        q="",
                        filter=types.InputMessagesFilterEmpty(),
                        min_date=None,
                        max_date=None,
                        offset_id=offset_id,
                        add_offset=0,
                        limit=100,
                        max_id=0,
                        min_id=0,
                        hash=0,
                    )
                )
            except errors.FloodWaitError as exc:
                if await self._flood_pause(exc):
                    continue
                self.notes.append(
                    f"Telegram попросил подождать {getattr(exc, 'seconds', 0)} с — "
                    f"сообщения «{title}» прочитаны не полностью"
                )
                return added
            except Exception as exc:  # noqa: BLE001 - история может быть недоступна
                logger.info("История чата «%s» недоступна: %s", title, exc)
                break
            messages = list(getattr(result, "messages", None) or [])
            if not messages:
                break
            users = {
                int(getattr(user, "id", 0) or 0): user
                for user in (getattr(result, "users", None) or [])
            }
            for message in messages:
                for user_id in self._message_user_ids(message):
                    user = users.get(user_id)
                    if user is None or not self._is_human(user):
                        continue
                    key = str(user_id)
                    if key in members:
                        continue
                    members[key] = user
                    self._origin.setdefault(key, title)
                    if url:
                        self._origin_url.setdefault(key, url)
                    added += 1
                if reacted is not None:
                    reactions = getattr(message, "reactions", None)
                    results = getattr(reactions, "results", None) or []
                    count = sum(int(getattr(item, "count", 0) or 0) for item in results)
                    if count and getattr(reactions, "can_see_list", True):
                        reacted.append((count, int(getattr(message, "id", 0) or 0)))
            last = messages[-1]
            offset_id = int(getattr(last, "id", 0) or 0)
        return added

    async def _chat_reaction_users(
        self,
        chat: object,
        message_ids: list[tuple[int, int]],
        members: dict[str, object],
        title: str,
        url: str = "",
    ) -> int:
        """Люди из списков реакций в связанном чате.

        Реактор не пишет в чат, но голосует под постом финансового канала —
        значит, он читает канал и с большой вероятностью на него подписан.
        Таких людей в списках участников нет.

        Берём только самые «реактивные» сообщения: в группе их сотни, а
        список реакций у большинства короткий — тратить на них запросы
        незачем.
        """
        from telethon import errors  # type: ignore import-not-found
        from telethon.tl import functions  # type: ignore import-not-found

        added = 0
        if not message_ids or not self._chat_reactions or self._chat_reaction_budget <= 0:
            return 0
        try:
            peer = await self._client.get_input_entity(chat)
        except Exception as exc:  # noqa: BLE001 - чат может быть недоступен
            logger.info("Чат %s недоступен: %s", title, exc)
            return 0

        ids = [
            message_id
            for _count, message_id in sorted(message_ids, reverse=True)[
                :CHAT_REACTION_MESSAGES
            ]
        ]
        deadline = self._chat_reaction_deadline or (
            time.monotonic() + CHAT_REACTION_SECONDS
        )
        for message_id in ids:
            if self._chat_reaction_budget <= 0 or time.monotonic() >= deadline:
                break
            offset = None
            for _page in range(REACTIONS_PAGES):
                if self._chat_reaction_budget <= 0 or time.monotonic() >= deadline:
                    break
                try:
                    result = await self._client(
                        functions.messages.GetMessageReactionsListRequest(
                            peer=peer, id=message_id, limit=100, offset=offset
                        )
                    )
                except errors.FloodWaitError as exc:
                    if await self._flood_pause(exc):
                        continue
                    break
                except Exception as exc:  # noqa: BLE001 - список может быть закрыт
                    logger.info("Список реакций в чате «%s» недоступен: %s", title, exc)
                    break
                self._chat_reaction_budget -= 1
                for user in getattr(result, "users", None) or []:
                    if not self._is_human(user):
                        continue
                    key = str(getattr(user, "id", "") or "")
                    if not key or key in members:
                        continue
                    members[key] = user
                    self._origin.setdefault(key, title)
                    if url:
                        self._origin_url.setdefault(key, url)
                    added += 1
                offset = getattr(result, "next_offset", None)
                if not offset:
                    break
        return added

    def _set_progress(
        self, stage: str, members: dict[str, object], rows: list[RawItem]
    ) -> None:
        """Обновить живой прогресс обхода: этап и сколько людей уже нашли."""
        self.progress = {
            "stage": stage,
            "contacts": len(members),
            "items": len(rows),
            "sources": 1,
        }

    def _excluded_slugs(self) -> set[str]:
        """Источники, которые пользователь исключил в Mini App."""
        if self._excluded_file is None:
            return set()
        try:
            data = json.loads(self._excluded_file.read_text(encoding="utf-8-sig"))
        except Exception:  # noqa: BLE001 - файла может не быть
            return set()
        slugs: set[str] = set()
        for item in data.get("tg") or []:
            slug = str(item).strip().lower().lstrip("@")
            slug = slug.split("?")[0].split("#")[0].rstrip("/")
            if slug.startswith("https://"):
                slug = slug[8:]
            if slug.startswith("t.me/"):
                slug = slug[5:]
            if "/" in slug:
                slug = slug.rsplit("/", 1)[-1]
            if slug:
                slugs.add(slug)
        return slugs

    async def _full_chat(self, entity: object) -> dict:
        """Полная карточка чата.

        Ключи: about (описание), participants_count (счётчик участников),
        hidden (список участников скрыт настройками чата) и linked_chat_id
        (привязанная группа, где живут комментарии канала-рассылки).
        """
        from telethon.tl import functions  # type: ignore import-not-found

        empty = {"about": "", "participants_count": 0, "hidden": False, "linked_chat_id": 0}
        try:
            result = await self._client(functions.channels.GetFullChannelRequest(channel=entity))
        except Exception as exc:  # noqa: BLE001 - описание и счётчик не обязательны
            logger.info("Полная карточка чата недоступна: %s", exc)
            return empty
        full_chat = getattr(result, "full_chat", result)
        about = str(getattr(full_chat, "about", "") or "").strip()
        try:
            count = int(getattr(full_chat, "participants_count", 0) or 0)
        except (TypeError, ValueError):
            count = 0
        try:
            linked = int(getattr(full_chat, "linked_chat_id", 0) or 0)
        except (TypeError, ValueError):
            linked = 0
        return {
            "about": about,
            "participants_count": count,
            "hidden": bool(getattr(full_chat, "participants_hidden", False)),
            "linked_chat_id": linked,
        }

    async def _channel_about(self, entity: object) -> str:
        """Описание канала/чата (если доступно)."""
        full = await self._full_chat(entity)
        return str(full.get("about") or "")

    @staticmethod
    def _collect_reactions(
        message: object, reacted: list[tuple[int, int]], polls: list[int]
    ) -> None:
        """Сообщения со списком реакций и открытыми опросами — источник участников."""
        reactions = getattr(message, "reactions", None)
        if reactions is not None:
            results = getattr(reactions, "results", None) or []
            count = sum(int(getattr(item, "count", 0) or 0) for item in results)
            if count and getattr(reactions, "can_see_list", True):
                reacted.append((count, int(getattr(message, "id", 0) or 0)))
        media = getattr(message, "media", None)
        poll = getattr(media, "poll", None) if media is not None else None
        if poll is not None and getattr(poll, "public_voters", False):
            polls.append(int(getattr(message, "id", 0) or 0))

    def _add_users(self, result: object, users: dict[str, object]) -> None:
        """Люди из ответа Telegram: без ботов и удалённых аккаунтов."""
        for user in getattr(result, "users", None) or []:
            if not self._is_human(user):
                continue
            key = str(getattr(user, "id", "") or "")
            if key:
                users.setdefault(key, user)

    async def _reaction_users(
        self, entity: object, reacted: list[tuple[int, int]], polls: list[int]
    ) -> tuple[list[object], int]:
        """Люди из списков реакций и голосов в открытых опросах.

        Telegram отдаёт списки постранично, поэтому читаем сначала самые
        «реактивные» сообщения и не больше REACTIONS_REQUESTS запросов за прогон.
        Возвращает людей и число сообщений, чьи списки прочитаны.
        """
        from telethon import errors  # type: ignore import-not-found
        from telethon.tl import functions  # type: ignore import-not-found

        if not (reacted or polls) or self._reactions_scan <= 0:
            return [], 0
        try:
            peer = await self._client.get_input_entity(entity)
        except Exception as exc:  # noqa: BLE001 - без peer списков не получить
            logger.info("Списки реакций недоступны: %s", exc)
            return [], 0

        jobs = [
            (functions.messages.GetMessageReactionsListRequest, message_id)
            for _count, message_id in sorted(reacted, reverse=True)[: self._reactions_scan]
        ]
        jobs += [
            (functions.messages.GetPollVotesRequest, message_id)
            for message_id in polls[: self._reactions_scan]
        ]

        users: dict[str, object] = {}
        budget = REACTIONS_REQUESTS
        deadline = time.monotonic() + REACTIONS_SECONDS
        checked = 0
        for request_type, message_id in jobs:
            if budget <= 0 or time.monotonic() >= deadline:
                break
            offset = None
            for _page in range(REACTIONS_PAGES):
                if budget <= 0 or time.monotonic() >= deadline:
                    break
                try:
                    result = await self._client(
                        request_type(peer=peer, id=message_id, limit=100, offset=offset)
                    )
                except errors.FloodWaitError as exc:
                    if await self._flood_pause(exc):
                        continue
                    self.notes.append(
                        f"Telegram попросил подождать {getattr(exc, 'seconds', 0)} с — "
                        "списки реакций прочитаны не полностью"
                    )
                    return list(users.values()), checked
                except Exception as exc:  # noqa: BLE001 - список может быть закрыт
                    logger.info("Список реакций сообщения %s недоступен: %s", message_id, exc)
                    break
                budget -= 1
                if _page == 0:
                    checked += 1
                self._add_users(result, users)
                offset = getattr(result, "next_offset", None)
                if not offset:
                    break
        if budget > 0 and time.monotonic() >= deadline:
            # Время вышло, а сообщения с реакциями ещё остались.
            self.notes.append(
                f"Списки реакций читались {REACTIONS_SECONDS // 60} мин — прочитано {checked} "
                "сообщений, остальные пропущены"
            )
        return list(users.values()), checked

    def _note_members(
        self,
        *,
        title: str,
        chat_kind: str = "",
        participants_count: int,
        api_total: int,
        found: int,
        with_contact: int,
        hidden: bool,
        complete: bool,
        from_reactions: int,
        linked_members: int = 0,
        from_search: int = 0,
    ) -> None:
        """Пояснения для приложения: почему участников меньше, чем в счётчике чата."""
        if not participants_count or complete:
            return
        sources = "авторы сообщений"
        if from_reactions:
            sources += ", реакции и голоса в опросах"
        if linked_members:
            sources += ", привязанная группа (сообщения, участники, комментарии)"
        if from_search:
            sources += ", глобальный поиск по бренду"
        if chat_kind == "канал":
            # Канал-рассылка: подписчиков Telegram не-админу не показывает,
            # а посты идут от имени канала — людей в самом канале нет.
            self.notes.append(
                f"«{title}»: канал-рассылка — {participants_count} подписчиков Telegram "
                "не показывает без прав администратора, а посты идут от имени канала. "
                f"Найдено {found} человек ({sources}), контакт есть у {with_contact}."
            )
            return
        if hidden:
            self.notes.append(
                f"«{title}»: список участников скрыт настройками чата — Telegram отдаёт "
                f"только {api_total} из {participants_count}. Найдено {found} человек "
                f"({sources})."
            )
        else:
            self.notes.append(
                f"«{title}»: Telegram отдал {api_total} участников из {participants_count} — "
                f"список неполный. Найдено {found} человек ({sources})."
            )
        if with_contact < found:
            tail = (
                "их Telegram ID выгружены отдельным листом"
                if self._id_contacts
                else "их Telegram ID не выгружаются"
            )
            self.notes.append(
                f"Из {found} найденных участников контакт есть у {with_contact}: у остальных "
                f"нет публичного @username, а телефоны Telegram не показывает — {tail}."
            )

    async def _participants(self, entity: object, username: str = "") -> list[object]:
        """Список участников — настолько полный, насколько отдаёт Telegram.

        В чатах со скрытым списком участников вернутся только администраторы;
        тогда основным источником становятся авторы сообщений.
        """
        try:
            users = await self._fetch_participants(entity, MEMBERS_HARD_LIMIT)
        except Exception as exc:  # noqa: BLE001 - список может быть недоступен
            logger.info("Список участников недоступен: %s", exc)
            users = []
        if users:
            return list(users)
        # Список подписчиков канала отдаёт только администратору. Если бот
        # назначен администратором — читаем список целиком.
        bot_users = await self._bot_participants(entity, username)
        if bot_users:
            self.notes.append(
                "Список подписчиков прочитан ботом-администратором: это полный "
                "список подписчиков канала, а не выборка из обсуждений."
            )
            return list(bot_users)
        return []

    async def _bot_participants(
        self, entity: object, username: str = "", limit: int = MEMBERS_HARD_LIMIT
    ) -> list[object]:
        """Список подписчиков через бота-администратора.

        Telegram не отдаёт список подписчиков канала обычному аккаунту:
        `channels.getParticipants` отвечает ChatAdminRequiredError. Если бота
        назначить администратором канала, он читает список целиком — это
        единственный способ получить полное покрытие подписчиков.
        """
        from telethon import errors  # noqa: PLC0415 - локальный импорт
        from telethon.tl import functions, types  # noqa: PLC0415

        if not self._bot_token:
            return []
        client = await self._ensure_bot_client()
        if client is None:
            return []
        try:
            # Адрес канала бот разрешает сам: чужую сущность он не знает.
            peer = await client.get_input_entity(username or entity)
        except Exception as exc:  # noqa: BLE001 - бот может не видеть канал
            logger.info("Бот не видит канал: %s", exc)
            return []

        users: list[object] = []
        offset = 0
        deadline = time.monotonic() + getattr(self, "_participants_seconds", PARTICIPANTS_SECONDS)
        while offset < limit and time.monotonic() < deadline:
            try:
                result = await client(
                    functions.channels.GetParticipantsRequest(
                        channel=peer,
                        filter=types.ChannelParticipantsSearch(q=""),
                        offset=offset,
                        limit=100,
                        hash=0,
                    )
                )
            except errors.ChatAdminRequiredError:
                self.notes.append(
                    "Список подписчиков канала закрыт: Telegram отдаёт его только "
                    "администраторам. Назначьте бота администратором канала "
                    "(«Управление каналом» → «Администраторы»), и парсер прочитает "
                    "список подписчиков целиком."
                )
                return []
            except errors.FloodWaitError as exc:
                if await self._flood_pause(exc):
                    continue
                return users
            except Exception as exc:  # noqa: BLE001 - список может быть закрыт
                logger.info("Список подписчиков через бота недоступен: %s", exc)
                break
            batch = list(getattr(result, "users", None) or [])
            if not batch:
                break
            users.extend(batch)
            participants = list(getattr(result, "participants", None) or [])
            offset += len(participants) or len(batch)
        return users

    async def _ensure_bot_client(self) -> object | None:
        """Клиент бота: своя сессия, чтобы не мешать пользовательской."""
        if self._bot_client is not None:
            return self._bot_client
        if not self._bot_token:
            return None
        try:
            from telethon import TelegramClient  # noqa: PLC0415 - локальный импорт
        except ImportError:  # pragma: no cover - зависит от окружения
            return None
        try:
            client = TelegramClient(
                self._bot_session_path,
                self._api_id,
                self._api_hash,
                flood_sleep_threshold=0,
                request_retries=1,
            )
            await client.start(bot_token=self._bot_token)
        except Exception as exc:  # noqa: BLE001 - бот может быть не настроен
            logger.info("Сессия бота недоступна: %s", exc)
            return None
        self._bot_client = client
        return client

    @staticmethod
    def _is_human(entity: object) -> bool:
        """Участник-человек: не бот, не удалённый аккаунт и не сам чат."""
        if getattr(entity, "bot", False) or getattr(entity, "deleted", False):
            return False
        # Telegram резервирует имена, оканчивающиеся на «bot», под ботов.
        # Такое имя — надёжный признак бота, даже когда флаг bot не пришёл
        # (например, в веб-превью или в ответе по поиску).
        username = str(getattr(entity, "username", "") or "").strip().lstrip("@").lower()
        if username and username.endswith("bot"):
            return False
        # У каналов и групп нет имени first_name — это не участник.
        return hasattr(entity, "first_name") or hasattr(entity, "phone")

    def _member_items(
        self,
        members: dict[str, object],
        entity: object,
        username: str,
        bios: dict[str, str] | None = None,
    ) -> list[RawItem]:
        """Карточки участников: @username, телефон и описание профиля."""
        items: list[RawItem] = []
        for user_id, user in members.items():
            if not user_id:
                continue
            if len(items) >= MEMBERS_HARD_LIMIT:
                logger.warning(
                    "Участников больше %s — остальных в выгрузку не берём", MEMBERS_HARD_LIMIT
                )
                break
            handle = str(getattr(user, "username", "") or "").strip().lstrip("@")
            phone = str(getattr(user, "phone", "") or "").strip()
            parts = []
            if handle:
                parts.append(f"@{handle}")
            if phone:
                parts.append(phone)
            bio = str((bios or {}).get(user_id, "") or "").strip()
            if bio:
                parts.append(bio)
            if not parts:
                # Участник без публичного ника и без видимого номера. Контактом
                # считаем его Telegram ID: по нему человека можно открыть через
                # tg://openmessage?user_id=…, если он разрешил поиск по id.
                if not self._id_contacts or not user_id.isdigit():
                    continue
                parts.append(f"{_ID_CONTACT_PREFIX}{user_id}")
            origin = getattr(self, "_origin", {}).get(user_id, "")
            origin_url = getattr(self, "_origin_url", {}).get(user_id, "")
            items.append(
                RawItem(
                    platform=self.platform,
                    source_key=username,
                    external_id=f"member:{user_id}",
                    text=" ".join(parts),
                    kind="member",
                    url=origin_url or self._chat_url(username),
                    author=self._entity_title(user, ""),
                    author_id=user_id,
                    published_at="",
                    meta={
                        "backend": "mtproto",
                        "entity": type(entity).__name__,
                        "member": True,
                        "author_username": handle,
                        "author_id": user_id,
                        "origin_chat": origin,
                        "origin_url": origin_url,
                    },
                )
            )
        return items

    async def _member_bios(self, members: dict[str, object], limit: int) -> dict[str, str]:
        """Описания профилей участников: там бывают почта, сайт и другие контакты.

        Сначала читаем тех, у кого нет публичного @username и телефона: для них
        описание профиля остаётся единственным шансом получить контакт.
        """
        from telethon import errors  # type: ignore import-not-found
        from telethon.tl import functions  # type: ignore import-not-found

        def has_contact(user: object) -> bool:
            return bool(
                str(getattr(user, "username", "") or "").strip()
                or str(getattr(user, "phone", "") or "").strip()
            )

        ordered = sorted(members.items(), key=lambda pair: (has_contact(pair[1]), pair[0]))
        bios: dict[str, str] = {}
        deadline = time.monotonic() + BIOS_SECONDS
        for user_id, user in ordered:
            if len(bios) >= limit or time.monotonic() >= deadline:
                break
            try:
                full = await self._client(functions.users.GetFullUserRequest(id=user))
            except errors.FloodWaitError as exc:
                if await self._flood_pause(exc):
                    continue
                self.notes.append(
                    f"Telegram попросил подождать {getattr(exc, 'seconds', 0)} с — "
                    "описания профилей прочитаны не полностью"
                )
                break
            except Exception as exc:  # noqa: BLE001 - профиль может быть недоступен
                logger.info("Профиль участника %s недоступен: %s", user_id, exc)
                continue
            about = str(getattr(full, "about", "") or "").strip()
            if about:
                bios[user_id] = about
        return bios

    async def _author_profiles(self, authors: dict[str, object]) -> dict[str, dict]:
        """Профили авторов: из bio вытаскиваются компания и сайт."""
        from telethon.tl import functions  # type: ignore import-not-found

        profiles: dict[str, dict] = {}
        # Ограничение обязательно: профилей читаем по одному запросу на человека,
        # а Telegram отвечает на них медленно и может попросить подождать. Без
        # потолка проход по авторам растягивался на десятки минут.
        deadline = time.monotonic() + AUTHOR_PROFILES_SECONDS
        for user_id, sender in list(authors.items())[:AUTHOR_PROFILES_MAX]:
            if time.monotonic() >= deadline:
                break
            try:
                full = await self._client(functions.users.GetFullUserRequest(id=sender))
            except Exception:  # noqa: BLE001 - профиль не обязателен
                continue
            about = str(getattr(full, "about", "") or "")
            links = [
                str(getattr(link, "url", "") or "")
                for link in (getattr(full, "links", None) or [])
            ]
            company = guess_company(about)
            website = guess_website(about) or next((link for link in links if link), "")
            if company or website:
                profiles[user_id] = {"company": company, "website": website}
        return profiles

    @classmethod
    def _message_url(cls, username: str, message_id: int) -> str:
        if cls._is_peer_id(username):
            raw = username.strip().lstrip("-")
            if raw.startswith("100"):
                raw = raw[3:]
            return f"https://t.me/c/{raw}/{message_id}"
        return f"https://t.me/{username}/{message_id}"

    def close(self) -> None:
        try:
            if self._bot_client is not None:
                self._loop.run_until_complete(self._bot_client.disconnect())
                self._bot_client = None
        except Exception:  # noqa: BLE001 - сессия бота могла не подключаться
            pass
        try:
            if self._loop is not None and not self._loop.is_closed():
                self._loop.run_until_complete(self._client.disconnect())
                self._loop.close()
        except Exception:  # noqa: BLE001 - сессия могла не подключаться
            pass


def _forward_sender(message: object) -> object:
    """Автор пересланного сообщения — человек, написавший исходный пост."""
    forward = getattr(message, "forward", None)
    if forward is None:
        return None
    return getattr(forward, "sender", None)


def _display_name(message: object) -> str:
    sender = getattr(message, "sender", None)
    if sender is None:
        return ""
    for attr in ("first_name", "last_name", "title", "username"):
        value = getattr(sender, attr, None)
        if value:
            return str(value)
    return ""


def is_telegram_link(value: str) -> bool:
    parsed = urlparse(value if "://" in value else f"https://{value}")
    return parsed.netloc.lower().removeprefix("www.") in {"t.me", "telegram.me"}
