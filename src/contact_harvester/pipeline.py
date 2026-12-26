"""Пайплайн сбора: источник → извлечение → нормализация → хранилище."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Callable, Iterable

from .engine import extract_contacts
from .models import CollectStats, Hit, RawItem, Source
from .sources.base import BaseSource
from .storage import Storage

logger = logging.getLogger(__name__)

# Файл со строкой подавления: контакты, которые нельзя собирать.
SUPPRESS_FILE = "suppress.txt"


def load_suppressions(path: str | Path) -> set[str]:
    """Загружает список контактов для исключения (opt-out)."""
    file_path = Path(path)
    if not file_path.is_file():
        return set()
    values: set[str] = set()
    for line in file_path.read_text(encoding="utf-8").splitlines():
        cleaned = line.strip()
        if cleaned and not cleaned.startswith("#"):
            values.add(cleaned.lower())
    return values


def is_suppressed(value: str, suppressions: set[str]) -> bool:
    """Проверяет, не подавлен ли контакт (по нормализованному виду и «сырому»)."""
    if not suppressions:
        return False
    lowered = value.lower()
    if lowered in suppressions:
        return True
    digits = "".join(ch for ch in lowered if ch.isdigit())
    if digits and digits in suppressions:
        return True
    # Ники сравниваем без ведущего «@» в обеих сторонах
    return lowered.lstrip("@") in {item.lstrip("@") for item in suppressions}


def enrich_contact(contact: Contact, item: RawItem, source: Source) -> Contact:
    """Дополняет карточку контакта данными об авторе и об организации.

    В карточку попадают: Telegram-ник и id аккаунта автора (для контактов
    типа telegram — сам контакт), компания и сайт — из профиля, из описания
    источника или из текста рядом с контактом.
    """
    meta = contact.meta
    item_meta = item.meta or {}
    source_meta = source.meta or {}

    platform = str(item.platform or source.platform or "").strip().lower()
    if platform == "telegram":
        # Ник и id — только для Telegram-источников.
        username = str(item_meta.get("author_username") or "").strip().lstrip("@")
        if username and not meta.get("tg_username"):
            meta["tg_username"] = username

        user_id = str(item_meta.get("author_id") or item.author_id or "").strip()
        if user_id and not meta.get("tg_user_id"):
            meta["tg_user_id"] = user_id

    for key in ("company", "website"):
        value = str(meta.get(key) or item_meta.get(key) or source_meta.get(key) or "").strip()
        if value:
            meta[key] = value
    return contact


class Collector:
    """Оркестрирует сбор контактов из одного или нескольких источников."""

    def __init__(
        self,
        storage: Storage,
        *,
        default_region: str = "RU",
        suppressions: set[str] | None = None,
        min_score: float = 0.0,
        phone_prefixes: list[str] | None = None,
        on_progress: Callable[[str], None] | None = None,
    ) -> None:
        self.storage = storage
        self.default_region = default_region
        self.suppressions = suppressions or set()
        self.min_score = min_score
        self.phone_prefixes = list(phone_prefixes or [])
        self.on_progress = on_progress or (lambda message: None)

    def collect_source(
        self,
        source_impl: BaseSource,
        target: str,
        *,
        limit: int = 500,
        skip_existing: bool = True,
    ) -> tuple[CollectStats, Source]:
        """Собирает один источник и сохраняет найденное в базу."""
        stats = CollectStats()
        should_skip = getattr(source_impl, "should_skip", None)
        if callable(should_skip) and should_skip(target):
            self.on_progress(f"Источник пропущен (бот): {target}")
            return stats, Source(platform=source_impl.platform, key=target)

        source = source_impl.resolve(target)
        self.storage.upsert_source(source)
        self.on_progress(f"Источник: {source.title or source.key} ({source.url})")

        hits: list[Hit] = []
        for item in source_impl.iter_items(source, limit=limit):
            stats.items_seen += 1
            if skip_existing and self.storage.item_exists(item.fingerprint):
                continue
            stats.items_new += 1

            # Сохраняем элемент сразу, даже если контактов в нём нет —
            # иначе повторный запуск будет сканировать его заново.
            item_id = self.storage.add_item(item, source.uid)

            contacts = extract_contacts(
                item.text,
                platform=item.platform,
                source_kind=item.kind,
                default_region=self.default_region,
                phone_prefixes=self.phone_prefixes or None,
            )
            for contact in contacts:
                if contact.score < self.min_score:
                    continue
                if is_suppressed(contact.normalized, self.suppressions) or is_suppressed(
                    contact.value, self.suppressions
                ):
                    continue
                enrich_contact(contact, item, source)
                contact_id = self.storage.upsert_contact(contact)
                if item_id and self.storage.link_contact(
                    contact_id, item_id, contact.context, contact.score
                ):
                    stats.hits += 1
                stats.contacts_found += 1
                hits.append(Hit(contact=contact, item=item, source=source))

        self.storage.commit()
        # Источник мог уточнить название при чтении (например, узнать реальное
        # имя канала) — сохраняем его, чтобы в выгрузке были названия, а не ключи.
        self.storage.upsert_source(source)
        self.on_progress(
            f"  просмотрено {stats.items_seen}, новых {stats.items_new}, "
            f"контактов {stats.contacts_found}, привязок {stats.hits}"
        )
        return stats, source

    def collect_many(
        self,
        source_impl: BaseSource,
        targets: Iterable[str],
        *,
        limit: int = 500,
        skip_existing: bool = True,
    ) -> CollectStats:
        """Обходит несколько целей одного источника."""
        total = CollectStats()
        for target in targets:
            try:
                stats, _ = self.collect_source(
                    source_impl, target, limit=limit, skip_existing=skip_existing
                )
                total.merge(stats)
            except Exception as exc:  # noqa: BLE001 - один источник не должен ронять прогон
                logger.error("Ошибка сбора %s: %s", target, exc)
                total.errors.append(f"{target}: {exc}")
                self.on_progress(f"  ОШИБКА {target}: {exc}")
        return total
