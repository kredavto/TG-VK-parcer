"""Источники данных: Telegram и VK."""

from .base import BaseSource
from .telegram import TelegramMTProtoSource, TelegramWebSource, parse_telegram_target
from .telegram_bot import TelegramBotError, TelegramBotSource
from .vk import VKOfficialSource, VKTarget, parse_vk_target

__all__ = [
    "BaseSource",
    "TelegramWebSource",
    "TelegramMTProtoSource",
    "TelegramBotSource",
    "TelegramBotError",
    "parse_telegram_target",
    "VKOfficialSource",
    "VKTarget",
    "parse_vk_target",
]
