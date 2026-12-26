"""Модели данных: исходные элементы, найденные контакты и результаты сбора."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable

# Типы контактов
PHONE = "phone"
EMAIL = "email"
TELEGRAM = "telegram"
TELEGRAM_ID = "telegram_id"
VK = "vk"
WEBSITE = "website"
USERNAME = "username"
OTHER_MESSENGER = "messenger"

CONTACT_KINDS = (
    PHONE,
    EMAIL,
    TELEGRAM,
    TELEGRAM_ID,
    VK,
    WEBSITE,
    USERNAME,
    OTHER_MESSENGER,
)


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(slots=True)
class Source:
    """Источник данных: открытый чат Telegram или сообщество VK."""

    platform: str
    key: str
    title: str = ""
    url: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def uid(self) -> str:
        return f"{self.platform}:{self.key}"


@dataclass(slots=True)
class RawItem:
    """Единица исходного контента: сообщение, комментарий, запись или описание."""

    platform: str
    source_key: str
    external_id: str
    text: str
    kind: str = "message"  # message | comment | post | bio | title
    url: str = ""
    author: str = ""
    author_id: str = ""
    published_at: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def fingerprint(self) -> str:
        """Стабильный ключ для дедупликации при повторных сборах."""
        raw = f"{self.platform}|{self.source_key}|{self.external_id}".encode("utf-8")
        return hashlib.sha1(raw).hexdigest()


@dataclass(slots=True)
class Contact:
    """Найденный контакт с нормализованным значением и оценкой достоверности."""

    kind: str
    value: str
    normalized: str
    display: str = ""
    score: float = 0.0
    name: str = ""
    context: str = ""
    source_kind: str = ""
    platform: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["meta"] = json.dumps(self.meta, ensure_ascii=False)
        return data


@dataclass(slots=True)
class Hit:
    """Связь «контакт ↔ найденное место в исходнике»."""

    contact: Contact
    item: RawItem
    source: Source

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.contact.kind,
            "value": self.contact.value,
            "normalized": self.contact.normalized,
            "display": self.contact.display,
            "score": round(self.contact.score, 3),
            "name": self.contact.name,
            "context": self.contact.context,
            "platform": self.platform_name,
            "source_kind": self.source.kind,
            "source_key": self.source.key,
            "source_title": self.source.title,
            "item_kind": self.item.kind,
            "item_url": self.item.url,
            "author": self.item.author,
            "published_at": self.item.published_at,
        }

    @property
    def platform_name(self) -> str:
        return self.item.platform


@dataclass(slots=True)
class CollectStats:
    """Счётчики хода сбора для отчётности."""

    items_seen: int = 0
    items_new: int = 0
    contacts_found: int = 0
    hits: int = 0
    requests: int = 0
    errors: list[str] = field(default_factory=list)

    def merge(self, other: "CollectStats") -> None:
        self.items_seen += other.items_seen
        self.items_new += other.items_new
        self.contacts_found += other.contacts_found
        self.hits += other.hits
        self.requests += other.requests
        self.errors.extend(other.errors)

    def to_dict(self) -> dict[str, Any]:
        return {
            "items_seen": self.items_seen,
            "items_new": self.items_new,
            "contacts_found": self.contacts_found,
            "hits": self.hits,
            "requests": self.requests,
            "errors": self.errors,
        }


def dedupe_hits(hits: Iterable[Hit]) -> list[Hit]:
    """Убирает дубликаты связок контакт↔элемент."""
    seen: set[tuple[str, str, str]] = set()
    unique: list[Hit] = []
    for hit in hits:
        key = (hit.contact.kind, hit.contact.normalized, hit.item.fingerprint)
        if key in seen:
            continue
        seen.add(key)
        unique.append(hit)
    return unique
