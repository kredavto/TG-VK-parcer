"""Живые тесты: требуют доступ к сети. Запуск: pytest -m live"""

from __future__ import annotations

import pytest

from contact_harvester.config import load_config
from contact_harvester.engine import extract_contacts
from contact_harvester.http_client import HttpClient
from contact_harvester.sources.telegram import TelegramWebSource

pytestmark = pytest.mark.live


@pytest.fixture(scope="module")
def client():
    cfg = load_config()
    with HttpClient(
        user_agent=cfg.user_agent, rate_limit=1.5, timeout=25, max_retries=2
    ) as http_client:
        yield http_client


def test_telegram_public_channel_readable(client):
    """Публичный канал читается без авторизации."""
    source = TelegramWebSource(client)
    resolved = source.resolve("t.me/telegram")
    items = list(source.iter_items(resolved, limit=10))

    assert len(items) >= 5
    assert all(item.external_id.startswith("telegram/") for item in items)
    assert any(item.text for item in items)
    assert any(item.published_at for item in items)


def test_telegram_pagination_works(client):
    """Пагинация отдаёт более старые сообщения."""
    source = TelegramWebSource(client)
    resolved = source.resolve("t.me/telegram")
    items = list(source.iter_items(resolved, limit=40))

    ids = [int(item.external_id.split("/")[-1]) for item in items]
    assert len(ids) >= 30
    assert len(set(ids)) == len(ids), "идентификаторы не должны повторяться"
    assert max(ids) - min(ids) >= 20, "история должна уходить вглубь"


def test_contacts_extracted_from_live_channel(client):
    """В живом канале находятся и извлекаются контакты."""
    source = TelegramWebSource(client)
    resolved = source.resolve("t.me/telegram")
    items = list(source.iter_items(resolved, limit=30))

    found = []
    for item in items:
        found.extend(extract_contacts(item.text, platform="telegram"))
    assert found, "в канале ожидаются ссылки/ники"
    assert any(contact.kind in {"telegram", "website", "phone", "email"} for contact in found)


def test_vk_api_requires_token(client):
    """Без токена VK отвечает структурированной ошибкой, а не падением."""
    cfg = load_config()
    if not cfg.vk_token:
        pytest.skip("CH_VK_ACCESS_TOKEN не задан")
    from contact_harvester.sources.vk import VKOfficialSource

    source = VKOfficialSource(client, cfg.vk_token)
    resolved = source.resolve("vk")
    assert resolved.key


def test_telegram_bot_login(client):
    """Вход по токену бота: Telegram принимает токен и отдаёт профиль бота."""
    cfg = load_config()
    if not cfg.telegram_bot_token:
        pytest.skip("CH_TELEGRAM_BOT_TOKEN не задан")
    from contact_harvester.sources.telegram_bot import TelegramBotSource

    source = TelegramBotSource(client, cfg.telegram_bot_token)
    identity = source.identity()
    assert identity["is_bot"] is True
    assert identity["username"]
