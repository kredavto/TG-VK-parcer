"""Базовые классы источников данных."""

from __future__ import annotations

import abc
from typing import Iterator

from ..models import RawItem, Source


class BaseSource(abc.ABC):
    """Источник постов/сообщений: отдаёт поток RawItem."""

    platform: str = "unknown"

    @abc.abstractmethod
    def resolve(self, target: str) -> Source:
        """Приводит цель (ссылку, @username, id) к каноническому источнику."""

    @abc.abstractmethod
    def iter_items(self, source: Source, limit: int = 500) -> Iterator[RawItem]:
        """Отдаёт элементы источника, не более limit штук."""

    def should_skip(self, target: str) -> bool:
        """Источник нужно исключить из разбора (например, это чат с ботом)."""
        return False

    def close(self) -> None:
        """Освобождает ресурсы."""
