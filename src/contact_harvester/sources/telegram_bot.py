"""Источник Telegram через Bot API: вход по токену бота.

Что даёт вход через бота:

* проверку входа (getMe) — не нужен ни номер телефона, ни MTProto;
* карточку чата (getChat): название, @username, описание — в описаниях каналов
  часто публикуют телефоны, почту и сайты;
* сообщения из буфера обновлений (getUpdates) — всё, что бот видит в чатах, где
  он состоит, включая закрытые каналы.

Чего бот не даёт: истории сообщений. Bot API не отдаёт прошлое — доступен только
буфер непрочитанных обновлений (обычно до ~24 часов). Для глубокой истории
открытых каналов используйте веб-превью (``--backend web``) или MTProto.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from ..http_client import HttpClient
from ..models import RawItem, Source
from .base import BaseSource
from .telegram import parse_telegram_target

logger = logging.getLogger(__name__)

BOT_API = "https://api.telegram.org"

#: Типы обновлений, которые нас интересуют.
ALLOWED_UPDATES = ("message", "edited_message", "channel_post", "edited_channel_post")

#: Ключи обновлений по порядку приоритета.
_MESSAGE_KEYS = ("channel_post", "edited_channel_post", "message", "edited_message")


class TelegramBotError(RuntimeError):
    """Ошибка Bot API Telegram."""


class TelegramBotSource(BaseSource):
    """Сбор из Telegram по токену бота."""

    platform = "telegram"

    def __init__(
        self,
        client: HttpClient,
        token: str,
        state_path: str | Path | None = None,
    ) -> None:
        if not token:
            raise ValueError(
                "Нужен токен Telegram-бота. Укажите CH_TELEGRAM_BOT_TOKEN в .env "
                "(токен выдаёт @BotFather)."
            )
        self.client = client
        self.token = token.strip()
        self.state_path = Path(state_path) if state_path else None
        self._me: dict[str, Any] = {}

    # --- Bot API ----------------------------------------------------------
    def _call(self, method: str, **params: Any) -> Any:
        url = f"{BOT_API}/bot{self.token}/{method}"
        response = self.client.get(url, params=params)
        try:
            data = response.json()
        except ValueError as exc:
            raise TelegramBotError(f"Telegram Bot API {method}: ответ не-JSON") from exc

        if not isinstance(data, dict) or not data.get("ok"):
            code = int(data.get("error_code") or 0) if isinstance(data, dict) else 0
            desc = (data.get("description") if isinstance(data, dict) else "") or "неизвестная ошибка"
            if code == 401:
                raise TelegramBotError(
                    "Telegram Bot API: токен отклонён (401). "
                    "Проверьте CH_TELEGRAM_BOT_TOKEN в .env."
                )
            raise TelegramBotError(f"Telegram Bot API {method}: [{code}] {desc}")
        return data.get("result")

    def identity(self) -> dict[str, Any]:
        """Кто мы: getMe — базовая проверка входа по токену."""
        if not self._me:
            self._me = self._call("getMe") or {}
        return self._me

    # --- Состояние буфера обновлений -------------------------------------
    def _load_state(self) -> dict[str, Any]:
        if not self.state_path or not self.state_path.is_file():
            return {"offset": 0, "pending": []}
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.warning("Файл состояния бота повреждён: %s", self.state_path)
            return {"offset": 0, "pending": []}
        if not isinstance(data, dict):
            return {"offset": 0, "pending": []}
        data.setdefault("offset", 0)
        data.setdefault("pending", [])
        if not isinstance(data["pending"], list):
            data["pending"] = []
        return data

    def _save_state(self, state: dict[str, Any]) -> None:
        if not self.state_path:
            return
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            self.state_path.write_text(
                json.dumps(state, ensure_ascii=False), encoding="utf-8"
            )
        except OSError as exc:  # pragma: no cover - зависит от ФС
            logger.warning("Не удалось сохранить состояние бота: %s", exc)

    def _fetch_updates(self, state: dict[str, Any]) -> list[dict[str, Any]]:
        """Забирает новые обновления и возвращает полный список (pending + новые)."""
        offset = int(state.get("offset") or 0)
        pending = list(state.get("pending") or [])

        try:
            fresh = self._call(
                "getUpdates",
                offset=offset,
                limit=100,
                timeout=0,
                allowed_updates=",".join(ALLOWED_UPDATES),
            ) or []
        except TelegramBotError as exc:
            logger.warning("getUpdates не удался: %s", exc)
            return pending

        highest = offset
        for update in fresh:
            update_id = int(update.get("update_id") or 0)
            if update_id >= highest:
                highest = update_id + 1
        state["offset"] = highest
        pending.extend(fresh)
        return pending

    # --- Источник ---------------------------------------------------------
    def resolve(self, target: str) -> Source:
        username, _ = parse_telegram_target(target)
        chat_id = username if username.lstrip("-").isdigit() else f"@{username}"

        try:
            chat = self._call("getChat", chat_id=chat_id) or {}
        except TelegramBotError as exc:
            raise TelegramBotError(
                f"Не удалось открыть чат {chat_id}: {exc}. "
                "Бот должен состоять в чате или канале — добавьте его администратором "
                "либо используйте --backend web для публичных каналов."
            ) from exc

        title = str(chat.get("title") or chat.get("username") or username)
        member_status = self._membership(chat)
        if member_status.startswith("нет-доступа"):
            logger.info(
                "Бот не состоит в чате %s — сообщения ему не видны. Добавьте @%s "
                "в канал администратором или используйте --backend web для истории.",
                username,
                self.identity().get("username") or "your_bot",
            )
        meta = {
            "backend": "bot",
            "bot_username": str(self.identity().get("username") or ""),
            "chat_id": str(chat.get("id") or ""),
            "chat_type": str(chat.get("type") or ""),
            "chat_username": str(chat.get("username") or ""),
            "description": str(chat.get("description") or ""),
            "member_status": member_status,
        }
        return Source(
            platform=self.platform,
            key=username,
            title=title,
            url=f"https://t.me/{chat.get('username') or username}",
            meta=meta,
        )

    def _membership(self, chat: dict[str, Any]) -> str:
        """Статус бота в чате: administrator / member / left / нет-доступа / unknown."""
        chat_id = chat.get("id")
        bot_id = self.identity().get("id")
        if not chat_id or not bot_id:
            return "unknown"
        try:
            member = self._call("getChatMember", chat_id=chat_id, user_id=bot_id) or {}
        except TelegramBotError as exc:
            # Бот не состоит в чате — список участников ему недоступен.
            if "member list is inaccessible" in str(exc):
                return "нет-доступа (бот не состоит в чате)"
            logger.info("Не удалось проверить статус бота в чате: %s", exc)
            return "unknown"
        return str(member.get("status") or "unknown")

    def iter_items(self, source: Source, limit: int = 500) -> Iterator[RawItem]:
        produced = 0

        # 1. Описание канала/чата — там часто публикуют контакты.
        description = str(source.meta.get("description") or "")
        if description.strip() and produced < limit:
            yield RawItem(
                platform=self.platform,
                source_key=source.key,
                external_id=f"bot-desc:{source.key}",
                text=description,
                kind="bio",
                url=source.url,
                author=source.title,
                published_at="",
                meta={"backend": "bot", "chat_id": source.meta.get("chat_id", "")},
            )
            produced += 1

        # 2. Сообщения из буфера обновлений.
        state = self._load_state()
        updates = self._fetch_updates(state)
        processed: set[int] = set()

        for update in updates:
            if produced >= limit:
                break
            update_id = int(update.get("update_id") or 0)
            item = self._update_to_item(update, source)
            if item is None:
                # Сообщение из другого чата — оставляем в очереди, чтобы не потерять.
                continue
            processed.add(update_id)
            yield item
            produced += 1

        state["pending"] = [
            update
            for update in updates
            if int(update.get("update_id") or 0) not in processed
        ]
        self._save_state(state)

    def _update_to_item(self, update: dict[str, Any], source: Source) -> RawItem | None:
        """Превращает обновление в элемент нужного чата (или None)."""
        message: dict[str, Any] | None = None
        for key in _MESSAGE_KEYS:
            candidate = update.get(key)
            if isinstance(candidate, dict) and candidate:
                message = candidate
                break
        if message is None:
            return None

        chat = message.get("chat") or {}
        if not self._same_chat(chat, source):
            return None

        text = str(message.get("text") or message.get("caption") or "")
        if not text.strip():
            return None

        message_id = message.get("message_id")
        chat_id = chat.get("id")
        sender = message.get("from") or {}
        username = str(sender.get("username") or "")
        user_id = str(sender.get("id") or "")
        return RawItem(
            platform=self.platform,
            source_key=source.key,
            external_id=f"bot:{chat_id}:{message_id}",
            text=text,
            kind="message",
            url=_message_link(chat, message_id),
            author=_author(message, chat),
            author_id=user_id,
            published_at=_iso_date(message.get("date")),
            meta={
                "backend": "bot",
                "chat_id": str(chat_id),
                "update_id": update.get("update_id"),
                "author_username": username,
                "author_id": user_id,
            },
        )

    @staticmethod
    def _same_chat(chat: dict[str, Any], source: Source) -> bool:
        expected_id = str(source.meta.get("chat_id") or "")
        chat_id = str(chat.get("id") or "")
        if expected_id and chat_id:
            return expected_id == chat_id

        expected_name = str(source.key or "").lower().lstrip("@")
        chat_name = str(chat.get("username") or "").lower()
        return bool(chat_name) and chat_name == expected_name


def _author(message: dict[str, Any], chat: dict[str, Any]) -> str:
    sender = message.get("from") or {}
    parts = [str(sender.get("first_name") or ""), str(sender.get("last_name") or "")]
    full = " ".join(part for part in parts if part)
    if full:
        return full
    if sender.get("username"):
        return f"@{sender['username']}"
    return str(chat.get("title") or "")


def _message_link(chat: dict[str, Any], message_id: Any) -> str:
    username = chat.get("username")
    if username:
        return f"https://t.me/{username}/{message_id}"
    raw = str(chat.get("id") or "")
    internal = raw[4:] if raw.startswith("-100") else raw.lstrip("-")
    return f"https://t.me/c/{internal}/{message_id}"


def _iso_date(value: Any) -> str:
    try:
        return datetime.fromtimestamp(int(value), tz=timezone.utc).isoformat(timespec="seconds")
    except (TypeError, ValueError, OSError):
        return ""
