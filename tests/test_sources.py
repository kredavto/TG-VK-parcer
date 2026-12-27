"""Тесты источников: разбор целей и разбор ответов (без сети)."""

from __future__ import annotations

import json
import time
from pathlib import Path

import httpx
import pytest

from contact_harvester.http_client import HttpClient
from contact_harvester.sources.telegram import (
    TelegramMTProtoSource,
    TelegramWebSource,
    parse_telegram_invite,
    parse_telegram_target,
)
from contact_harvester.sources.telegram_bot import TelegramBotError, TelegramBotSource
from contact_harvester.sources.vk import (
    VKOfficialSource,
    VKApiError,
    parse_vk_target,
)

FIXTURES = Path(__file__).parent / "fixtures"


def tg_fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def bot_fixture(name: str) -> dict:
    """Загружает один из ответов Bot API Telegram из общей фикстуры."""
    return json.loads((FIXTURES / "tg_bot_api.json").read_text(encoding="utf-8"))[name]


def vk_fixture(name: str) -> dict:
    """Загружает один из ответов API VK из общей фикстуры."""
    return json.loads((FIXTURES / "vk_api.json").read_text(encoding="utf-8"))[name]


def make_client(handler) -> HttpClient:
    """HTTP-клиент с подставным транспортом."""
    client = HttpClient(user_agent="test-agent", rate_limit=1000.0)
    client._client = httpx.Client(
        transport=httpx.MockTransport(handler),
        headers={"User-Agent": "test-agent"},
        follow_redirects=True,
    )
    return client


class TestTelegramTargetParsing:
    @pytest.mark.parametrize(
        "target,expected",
        [
            ("@durov", ("durov", "")),
            ("t.me/durov", ("durov", "")),
            ("https://t.me/durov", ("durov", "")),
            ("https://t.me/durov/562", ("durov", "562")),
            ("telegram.me/chat", ("chat", "")),
        ],
    )
    def test_parse(self, target, expected):
        assert parse_telegram_target(target) == expected

    def test_invite_link_rejected(self):
        with pytest.raises(ValueError):
            parse_telegram_target("https://t.me/+AbCdEf")

    @pytest.mark.parametrize(
        "target,expected",
        [
            ("https://t.me/+gFeLK02k4r85Zjk6", "gFeLK02k4r85Zjk6"),
            ("t.me/+AbCdEf", "AbCdEf"),
            ("https://t.me/joinchat/AbCdEf", "AbCdEf"),
            ("https://telegram.me/+AbCdEf", "AbCdEf"),
        ],
    )
    def test_invite_hash(self, target, expected):
        assert parse_telegram_invite(target) == expected

    @pytest.mark.parametrize(
        "target",
        ["@durov", "https://t.me/durov", "https://t.me/durov/562", "t.me/chat", ""],
    )
    def test_invite_hash_empty_for_public_targets(self, target):
        assert parse_telegram_invite(target) == ""


class TestTelegramWebSource:
    def test_parses_messages(self):
        html = tg_fixture("tg_preview.html")
        client = make_client(lambda request: httpx.Response(200, text=html))
        source = TelegramWebSource(client)
        resolved = source.resolve("t.me/kazan_jobs")
        items = list(source.iter_items(resolved, limit=10))

        assert len(items) == 3
        first = items[0]
        assert first.external_id == "kazan_jobs/101"
        assert first.author == "Работа в Казани"
        assert first.published_at.startswith("2026-11-20")
        assert "+7 (917) 123-45-67" in first.text
        assert first.url.startswith("https://t.me/")

    def test_pagination_uses_before(self):
        pages = {
            "https://t.me/s/kazan_jobs": tg_fixture("tg_preview.html"),
            "https://t.me/s/kazan_jobs?before=101": tg_fixture("tg_preview_2.html"),
        }
        requested: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requested.append(str(request.url))
            return httpx.Response(200, text=pages.get(str(request.url), "<html></html>"))

        client = make_client(handler)
        source = TelegramWebSource(client)
        items = list(source.iter_items(source.resolve("t.me/kazan_jobs"), limit=10))

        assert len(items) == 4
        assert any("before=101" in url for url in requested)

    def test_empty_channel(self):
        client = make_client(lambda request: httpx.Response(200, text="<html></html>"))
        source = TelegramWebSource(client)
        assert list(source.iter_items(source.resolve("t.me/nothing"), limit=10)) == []

    def test_non_200_stops_iteration(self):
        client = make_client(lambda request: httpx.Response(404, text=""))
        source = TelegramWebSource(client)
        assert list(source.iter_items(source.resolve("t.me/missing"), limit=10)) == []


class TestTelegramMTProtoPeerIds:
    """Чаты без публичного @username адресуются числовым peer-id."""

    def test_detects_peer_id(self):
        assert TelegramMTProtoSource._is_peer_id("-1001819716749")
        assert TelegramMTProtoSource._is_peer_id("1819716749")
        assert not TelegramMTProtoSource._is_peer_id("put_invest")
        assert not TelegramMTProtoSource._is_peer_id("@put_invest")

    def test_chat_url_for_username(self):
        assert TelegramMTProtoSource._chat_url("put_invest") == "https://t.me/put_invest"

    def test_chat_url_for_peer_id(self):
        assert (
            TelegramMTProtoSource._chat_url("-1001819716749")
            == "https://t.me/c/1819716749"
        )

    def test_message_url_for_peer_id(self):
        assert (
            TelegramMTProtoSource._message_url("-1001819716749", 42)
            == "https://t.me/c/1819716749/42"
        )

    def test_message_url_for_username(self):
        assert (
            TelegramMTProtoSource._message_url("put_invest", 42)
            == "https://t.me/put_invest/42"
        )


class TestTelegramMembers:
    """Участники чата: список из API плюс авторы сообщений."""

    @staticmethod
    def _source():
        # Telethon в тестах не нужен: методы работают с готовыми объектами.
        source = object.__new__(TelegramMTProtoSource)
        source._members = True
        source._members_scan = 100
        source._reactions_scan = 10
        source._bios_scan = 0
        source._global_search = True
        source._global_search_pages = 2
        source._id_contacts = True
        source._invite_entities = {}
        source.notes = []
        source._bot_token = ""
        source._bot_client = None
        return source

    def test_human_detection(self):
        from types import SimpleNamespace

        assert TelegramMTProtoSource._is_human(
            SimpleNamespace(first_name="Иван", bot=False, deleted=False)
        )
        assert not TelegramMTProtoSource._is_human(SimpleNamespace(first_name="Бот", bot=True))
        assert not TelegramMTProtoSource._is_human(SimpleNamespace(first_name="", deleted=True))
        assert not TelegramMTProtoSource._is_human(SimpleNamespace(title="Канал", broadcast=True))
        # Имя, оканчивающееся на «bot», — тоже бот: такие имена зарезервированы.
        assert not TelegramMTProtoSource._is_human(
            SimpleNamespace(first_name="Помощник", username="helper_bot", bot=False, deleted=False)
        )

    def test_member_items_use_username_and_phone(self):
        from types import SimpleNamespace

        source = self._source()
        members = {
            "1": SimpleNamespace(id=1, username="ivan", phone="", first_name="Иван", last_name=""),
            "2": SimpleNamespace(
                id=2, username="", phone="+79990001122", first_name="Пётр", last_name=""
            ),
            "3": SimpleNamespace(id=3, username="", phone="", first_name="Без", last_name="контакта"),
            "": SimpleNamespace(id=0, username="ghost", phone="", first_name="", last_name=""),
        }

        items = source._member_items(members, SimpleNamespace(), "chat")

        # Третий участник без ника и телефона попадает в выгрузку по Telegram ID.
        assert [item.external_id for item in items] == ["member:1", "member:2", "member:3"]
        assert items[0].text == "@ivan"
        assert items[1].text == "+79990001122"
        assert items[2].text == "tg:3"
        assert {item.kind for item in items} == {"member"}
        assert items[0].meta["author_username"] == "ivan"
        assert items[0].meta["author_id"] == "1"

    def test_member_items_without_id_contacts(self):
        from types import SimpleNamespace

        source = self._source()
        source._id_contacts = False
        members = {
            "3": SimpleNamespace(id=3, username="", phone="", first_name="Без", last_name="контакта"),
        }

        assert source._member_items(members, SimpleNamespace(), "chat") == []

    def test_member_id_yields_contact(self):
        from types import SimpleNamespace

        from contact_harvester.engine import extract_contacts

        source = self._source()
        members = {
            "3": SimpleNamespace(id=3, username="", phone="", first_name="Без", last_name="ника"),
        }
        item = source._member_items(members, SimpleNamespace(), "chat")[0]

        contacts = extract_contacts(item.text, platform="telegram", source_kind=item.kind)
        ids = [contact for contact in contacts if contact.kind == "telegram_id"]
        assert len(ids) == 1
        assert ids[0].normalized == "3"
        assert "user_id=3" in ids[0].display

    def test_member_text_yields_contacts(self):
        from types import SimpleNamespace

        from contact_harvester.engine import extract_contacts

        source = self._source()
        members = {
            "1": SimpleNamespace(id=1, username="ivan", phone="", first_name="Иван", last_name=""),
        }
        item = source._member_items(members, SimpleNamespace(), "chat")[0]

        contacts = extract_contacts(item.text, platform="telegram", source_kind=item.kind)
        kinds = {contact.kind for contact in contacts}
        assert "telegram" in kinds

    def test_member_items_append_bio(self):
        from types import SimpleNamespace

        source = self._source()
        source._id_contacts = False
        members = {
            "1": SimpleNamespace(id=1, username="", phone="", first_name="Без", last_name="ника"),
        }

        without = source._member_items(members, SimpleNamespace(), "chat")
        with_bio = source._member_items(
            members, SimpleNamespace(), "chat", {"1": "Почта ivan@example.com"}
        )

        # Без описания контакта нет, с описанием — появляется почта.
        assert without == []
        assert len(with_bio) == 1
        assert "ivan@example.com" in with_bio[0].text

    def test_member_bios_prefer_members_without_contact(self):
        pytest.importorskip("telethon")
        import asyncio
        from types import SimpleNamespace

        source = self._source()

        requested: list[int] = []

        class FakeClient:
            async def __call__(self, request):
                user_id = int(getattr(request.id, "id", 0))
                requested.append(user_id)
                return SimpleNamespace(about=f"Описание {user_id}")

        source._client = FakeClient()

        members = {
            "1": SimpleNamespace(id=1, username="ivan", phone="", first_name="Иван", last_name=""),
            "2": SimpleNamespace(id=2, username="", phone="", first_name="Без", last_name="ника"),
        }

        bios = asyncio.run(source._member_bios(members, 1))

        # Лимит на одного — сначала тот, у кого нет ни ника, ни телефона.
        assert requested == [2]
        assert bios == {"2": "Описание 2"}

    def test_search_queries_from_title_and_username(self):
        queries = TelegramMTProtoSource._search_queries(
            "FREEDOM FINANCE OFFICIAL", "FREEDOMFINANCE"
        )
        assert queries[:2] == ["FREEDOM FINANCE", "FREEDOMFINANCE"]
        assert "Канал новостей" not in queries
        assert TelegramMTProtoSource._search_queries("Канал новостей", "news")[:1] == ["news"]

    def test_search_queries_use_brand_from_description(self):
        """Из описания канала берём название компании и тикер — по ним ищем людей."""
        about = (
            "Freedom Finance Global – брокерская компания в составе "
            "Freedom Holding Corp. (NASDAQ: FRHC)"
        )
        queries = TelegramMTProtoSource._search_queries(
            "FREEDOM FINANCE OFFICIAL", "FREEDOMFINANCE", about
        )

        assert queries[:2] == ["FREEDOM FINANCE", "FREEDOMFINANCE"]
        assert "Freedom Finance Global" in queries
        assert "Freedom Holding" in queries
        assert "FRHC" in queries

    def test_brand_phrases_drop_service_words(self):
        assert TelegramMTProtoSource._brand_phrases(
            "Freedom Holding Corp. (NASDAQ: FRHC)"
        ) == ["Freedom Holding", "FRHC"]

    def test_search_queries_include_russian_transliteration(self):
        """Русские чаты пишут бренд транслитерацией — ищим и их тоже."""
        queries = TelegramMTProtoSource._search_queries(
            "FREEDOM FINANCE OFFICIAL", "FREEDOMFINANCE"
        )

        assert "FREEDOM FINANCE" in queries
        assert "ФРИДОМ ФИНАНС" in queries
        assert TelegramMTProtoSource._translit("Freedom Finance") == "ФРИДОМ ФИНАНС"

    def test_global_search_collects_people_from_public_chats(self):
        pytest.importorskip("telethon")
        import asyncio
        from types import SimpleNamespace

        from telethon.tl import types

        source = self._source()

        class FakeClient:
            async def __call__(self, request):
                return SimpleNamespace(
                    messages=[
                        SimpleNamespace(
                            id=5,
                            peer_id=types.PeerChannel(channel_id=777),
                            from_id=types.PeerUser(user_id=42),
                            sender=SimpleNamespace(first_name="Лид"),
                            message="Пишите @lead, почта lead@example.ru",
                        ),
                        SimpleNamespace(
                            id=6,
                            peer_id=types.PeerUser(user_id=42),
                            from_id=types.PeerUser(user_id=42),
                            sender=SimpleNamespace(first_name="Лид"),
                            message="Личный диалог: +79990001122",
                        ),
                    ],
                    users=[
                        SimpleNamespace(
                            id=42, username="lead", bot=False, deleted=False, first_name="Лид"
                        )
                    ],
                    chats=[SimpleNamespace(id=777, title="Группа", megagroup=True)],
                    next_rate=1,
                )

        source._client = FakeClient()
        members: dict = {}
        rows: list = []

        stats = asyncio.run(
            source._scan_global_search(
                "channel",
                title="FREEDOM FINANCE",
                queries=["FREEDOM FINANCE"],
                pages=1,
                rows=rows,
                members=members,
            )
        )

        assert stats["people"] == 1
        assert stats["with_username"] == 1
        assert "42" in members
        # Сообщение из личного диалога не берём — только публичные чаты.
        assert len(rows) == 1
        assert rows[0].external_id == "search:777:5"

    def test_full_chat_reads_description_and_count(self):
        pytest.importorskip("telethon")
        import asyncio
        from types import SimpleNamespace

        source = self._source()

        class FakeClient:
            async def __call__(self, request):
                return SimpleNamespace(
                    full_chat=SimpleNamespace(
                        about="Описание чата",
                        participants_count=762,
                        participants_hidden=True,
                        linked_chat_id=-1001234567890,
                    )
                )

        source._client = FakeClient()

        full = asyncio.run(source._full_chat(SimpleNamespace()))
        assert full["about"] == "Описание чата"
        assert full["participants_count"] == 762
        assert full["hidden"] is True
        assert full["linked_chat_id"] == -1001234567890

    def test_full_chat_survives_error(self):
        pytest.importorskip("telethon")
        import asyncio
        from types import SimpleNamespace

        source = self._source()

        class BrokenClient:
            async def __call__(self, request):
                raise RuntimeError("сеть недоступна")

        source._client = BrokenClient()

        full = asyncio.run(source._full_chat(SimpleNamespace()))
        assert full == {"about": "", "participants_count": 0, "hidden": False, "linked_chat_id": 0}

    def test_participants_empty_when_list_is_unavailable(self):
        import asyncio
        from types import SimpleNamespace

        source = self._source()

        class BrokenClient:
            async def get_participants(self, entity, limit=None):
                raise RuntimeError("список скрыт")

        source._client = BrokenClient()

        assert asyncio.run(source._participants(SimpleNamespace())) == []

    def test_participants_read_through_admin_bot(self):
        """Бот-администратор читает список подписчиков канала целиком."""
        import asyncio
        from types import SimpleNamespace

        pytest.importorskip("telethon")

        source = self._source()
        source._bot_token = "123:ABC"

        class BrokenClient:
            async def get_input_entity(self, entity):
                raise RuntimeError("нужны права администратора")

            async def __call__(self, request):
                raise RuntimeError("нужны права администратора")

        source._client = BrokenClient()

        class BotClient:
            def __init__(self):
                self.calls = 0

            async def get_input_entity(self, entity):
                return entity

            async def __call__(self, request):
                self.calls += 1
                if self.calls > 1:
                    # Telegram в конце списка отдаёт пустую страницу.
                    return SimpleNamespace(users=[], participants=[])
                return SimpleNamespace(
                    users=[
                        SimpleNamespace(
                            id=501, username="sub", first_name="Подписчик", bot=False, deleted=False
                        )
                    ],
                    participants=[SimpleNamespace(user_id=501)],
                )

        async def fake_bot_client():
            return BotClient()

        source._ensure_bot_client = fake_bot_client

        users = asyncio.run(source._participants(SimpleNamespace(), "bcs_world_of_investments"))

        assert [user.id for user in users] == [501]
        assert any("ботом-администратором" in note for note in source.notes)

    def test_admin_bot_note_when_rights_missing(self):
        """Без прав администратора парсер объясняет, как получить полный список."""
        import asyncio
        from types import SimpleNamespace

        pytest.importorskip("telethon")
        from telethon.errors import ChatAdminRequiredError

        source = self._source()
        source._bot_token = "123:ABC"

        class BrokenClient:
            async def get_input_entity(self, entity):
                raise RuntimeError("нужны права администратора")

            async def __call__(self, request):
                raise RuntimeError("нужны права администратора")

        source._client = BrokenClient()

        class BotClient:
            async def get_input_entity(self, entity):
                return entity

            async def __call__(self, request):
                raise ChatAdminRequiredError(request=None)

        async def fake_bot_client():
            return BotClient()

        source._ensure_bot_client = fake_bot_client

        users = asyncio.run(source._participants(SimpleNamespace(), "bcs_world_of_investments"))

        assert users == []
        assert any("администратор" in note for note in source.notes)

    def test_collect_reactions_skips_hidden_lists(self):
        from types import SimpleNamespace

        def message(mid, counts, can_see=True, poll=False, public_voters=False):
            reactions = SimpleNamespace(
                results=[SimpleNamespace(count=count) for count in counts],
                can_see_list=can_see,
            )
            media = None
            if poll:
                media = SimpleNamespace(poll=SimpleNamespace(public_voters=public_voters))
            return SimpleNamespace(id=mid, reactions=reactions, media=media)

        reacted: list[tuple[int, int]] = []
        polls: list[int] = []

        TelegramMTProtoSource._collect_reactions(message(1, [2, 3]), reacted, polls)
        TelegramMTProtoSource._collect_reactions(message(2, [5], can_see=False), reacted, polls)
        TelegramMTProtoSource._collect_reactions(message(3, []), reacted, polls)
        TelegramMTProtoSource._collect_reactions(
            message(4, [1], poll=True, public_voters=True), reacted, polls
        )
        TelegramMTProtoSource._collect_reactions(
            message(5, [], poll=True, public_voters=False), reacted, polls
        )

        assert reacted == [(5, 1), (1, 4)]
        assert polls == [4]

    def test_reaction_users_paginate_and_skip_bots(self):
        pytest.importorskip("telethon")
        import asyncio
        from types import SimpleNamespace

        from telethon.tl import types

        source = self._source()
        source._reactions_scan = 5

        pages = {
            None: SimpleNamespace(
                users=[
                    SimpleNamespace(
                        id=1, username="ivan", first_name="Иван", bot=False, deleted=False
                    ),
                    SimpleNamespace(
                        id=2, username="", first_name="Бот", bot=True, deleted=False
                    ),
                ],
                next_offset="10",
            ),
            "10": SimpleNamespace(
                users=[
                    SimpleNamespace(
                        id=3, username="petr", first_name="Пётр", bot=False, deleted=False
                    )
                ],
                next_offset=None,
            ),
        }
        calls: list[tuple[int, str | None]] = []

        class FakeClient:
            async def get_input_entity(self, entity):
                return types.InputPeerEmpty()

            async def __call__(self, request):
                offset = getattr(request, "offset", None)
                calls.append((int(request.id), offset))
                return pages[offset]

        source._client = FakeClient()

        users, checked = asyncio.run(
            source._reaction_users(SimpleNamespace(), [(7, 100), (3, 200)], [300])
        )

        assert sorted(str(user.id) for user in users) == ["1", "3"]
        # Сначала самое «реактивное» сообщение, потом остальные и опрос.
        assert [call[0] for call in calls] == [100, 100, 200, 200, 300, 300]
        assert checked == 3

    def test_reaction_users_stop_on_flood_wait(self):
        pytest.importorskip("telethon")
        import asyncio
        from types import SimpleNamespace

        from telethon import errors

        source = self._source()
        source._reactions_scan = 5

        class FakeClient:
            async def get_input_entity(self, entity):
                return "peer"

            async def __call__(self, request):
                raise errors.FloodWaitError(request=None, capture=42)

        source._client = FakeClient()

        users, checked = asyncio.run(source._reaction_users(SimpleNamespace(), [(5, 1)], []))

        assert users == []
        assert checked == 0
        assert any("подождать" in note for note in source.notes)

    def test_notes_explain_hidden_members(self):
        source = self._source()

        source._note_members(
            title="BYBIT Комьюнити",
            participants_count=106441,
            api_total=17,
            found=2734,
            with_contact=1755,
            hidden=True,
            complete=False,
            from_reactions=120,
        )

        assert len(source.notes) == 2
        assert "скрыт настройками чата" in source.notes[0]
        assert "17 из 106441" in source.notes[0]
        assert "реакции" in source.notes[0]
        assert "контакт есть у 1755" in source.notes[1]

    def test_notes_explain_broadcast_channel(self):
        source = self._source()

        source._note_members(
            title="FREEDOM FINANCE OFFICIAL",
            chat_kind="канал",
            participants_count=25322,
            api_total=0,
            found=0,
            with_contact=0,
            hidden=False,
            complete=False,
            from_reactions=0,
        )

        assert len(source.notes) == 1
        assert "канал-рассылка" in source.notes[0]
        assert "25322 подписчиков" in source.notes[0]
        assert "прав администратора" in source.notes[0]

    def test_scan_messages_collects_forward_authors(self):
        pytest.importorskip("telethon")
        import asyncio
        from types import SimpleNamespace

        source = self._source()

        author = SimpleNamespace(
            id=7, username="forwarder", first_name="Ф", last_name="", bot=False, deleted=False
        )
        message = SimpleNamespace(
            id=5,
            message="Пост",
            sender=SimpleNamespace(id=1, title="Канал", broadcast=True),
            forward=SimpleNamespace(sender=author),
            date=None,
        )

        class FakeClient:
            async def iter_messages(self, entity, limit=None):
                yield message

        source._client = FakeClient()

        members: dict[str, object] = {}
        rows: list[object] = []
        iterated = asyncio.run(
            source._scan_messages(
                SimpleNamespace(),
                "chat",
                limit=10,
                scan=10,
                rows=rows,
                members=members,
                authors={},
                reacted=[],
                polls=[],
                collect_reactions=False,
            )
        )

        assert iterated == 1
        # Автор поста — сам канал, а вот автор пересланного сообщения — человек.
        assert set(members) == {"7"}
        assert len(rows) == 1
        assert rows[0].external_id == "5"

    def test_scan_messages_survives_flood_wait(self):
        pytest.importorskip("telethon")
        import asyncio
        from types import SimpleNamespace

        from telethon import errors

        source = self._source()
        source._flood_wait_budget = 60
        source._flood_wait_spent = 0

        calls: list[int | None] = []

        def post(message_id: int, text: str):
            return SimpleNamespace(
                id=message_id,
                message=text,
                sender=SimpleNamespace(id=1, title="Канал", broadcast=True),
                forward=None,
                date=None,
            )

        class FakeClient:
            def iter_messages(self, entity, limit=None, offset_id=None):
                calls.append(offset_id)

                async def gen():
                    if offset_id is None:
                        # Первая страница: одно сообщение, потом Telegram просит подождать.
                        yield post(42, "Пост")
                        raise errors.FloodWaitError(request=None, capture=3)
                    # Продолжение — с последнего прочитанного сообщения.
                    yield post(41, "Старый пост")

                return gen()

        source._client = FakeClient()

        async def no_sleep(seconds):
            return None

        original_sleep = asyncio.sleep
        asyncio.sleep = no_sleep
        try:
            rows: list[object] = []
            iterated = asyncio.run(
                source._scan_messages(
                    SimpleNamespace(),
                    "chat",
                    limit=10,
                    scan=10,
                    rows=rows,
                    members={},
                    authors={},
                    reacted=[],
                    polls=[],
                    collect_reactions=False,
                )
            )
        finally:
            asyncio.sleep = original_sleep

        # Пауза не оборвала обход: сообщения прочитаны, а бюджет ожидания потрачен.
        assert iterated == 2
        assert [row.external_id for row in rows] == ["42", "41"]
        assert source._flood_wait_spent == 3
        # Второй заход продолжился с последнего прочитанного сообщения.
        assert calls == [None, 42]

    def test_scan_messages_gives_up_when_flood_budget_exhausted(self):
        pytest.importorskip("telethon")
        import asyncio
        from types import SimpleNamespace

        from telethon import errors

        source = self._source()
        source._flood_wait_budget = 1
        source._flood_wait_spent = 0

        class FakeClient:
            def iter_messages(self, entity, limit=None, offset_id=None):
                async def gen():
                    raise errors.FloodWaitError(request=None, capture=30)
                    yield  # pragma: no cover - unreachable

                return gen()

        source._client = FakeClient()

        async def no_sleep(seconds):
            return None

        original_sleep = asyncio.sleep
        asyncio.sleep = no_sleep
        try:
            with pytest.raises(errors.FloodWaitError):
                asyncio.run(
                    source._scan_messages(
                        SimpleNamespace(),
                        "chat",
                        limit=10,
                        scan=10,
                        rows=[],
                        members={},
                        authors={},
                        reacted=[],
                        polls=[],
                        collect_reactions=False,
                    )
                )
        finally:
            asyncio.sleep = original_sleep

    def test_notes_silent_when_list_is_complete(self):
        source = self._source()

        source._note_members(
            title="Чат",
            participants_count=100,
            api_total=100,
            found=100,
            with_contact=100,
            hidden=False,
            complete=True,
            from_reactions=0,
        )

        assert source.notes == []


class TestTelegramBotSource:
    """Вход в Telegram по токену бота (Bot API)."""

    def _bot_client(self, **overrides: object) -> HttpClient:
        responses: dict[str, object] = {
            "getMe": bot_fixture("getMe"),
            "getChat": bot_fixture("getChat"),
            "getChatMember": bot_fixture("getChatMember"),
            "getUpdates": bot_fixture("getUpdates"),
        }
        responses.update(overrides)

        def handler(request: httpx.Request) -> httpx.Response:
            method = request.url.path.rsplit("/", 1)[-1]
            payload = responses.get(method)
            if payload is None:
                return httpx.Response(
                    200, json={"ok": False, "error_code": 404, "description": f"unknown method {method}"}
                )
            return httpx.Response(200, json=payload)

        return make_client(handler)

    def test_token_required(self):
        client = self._bot_client()
        with pytest.raises(ValueError):
            TelegramBotSource(client, "")

    def test_identity(self):
        client = self._bot_client()
        source = TelegramBotSource(client, "123:ABC")
        identity = source.identity()
        assert identity["username"] == "hr_harvester_bot"
        assert identity["is_bot"] is True

    def test_invalid_token_is_reported(self):
        client = self._bot_client(getMe=bot_fixture("error_unauthorized"))
        source = TelegramBotSource(client, "bad")
        with pytest.raises(TelegramBotError) as exc:
            source.identity()
        assert "401" in str(exc.value)

    def test_resolve_chat(self):
        client = self._bot_client()
        source = TelegramBotSource(client, "123:ABC")
        resolved = source.resolve("@kazan_jobs")

        assert resolved.title == "Работа в Казани"
        assert resolved.meta["backend"] == "bot"
        assert resolved.meta["chat_id"] == "-1001234567890"
        assert resolved.meta["member_status"] == "administrator"
        assert "+7 (917) 123-45-67" in resolved.meta["description"]

    def test_iter_items_yields_description_and_posts(self, tmp_path: Path):
        client = self._bot_client()
        source = TelegramBotSource(client, "123:ABC", state_path=tmp_path / "state.json")
        resolved = source.resolve("@kazan_jobs")
        items = list(source.iter_items(resolved, limit=10))

        kinds = [item.kind for item in items]
        assert kinds == ["bio", "message"]

        message = items[1]
        assert message.external_id == "bot:-1001234567890:101"
        assert "+7 (917) 123-45-67" in message.text
        assert message.url == "https://t.me/kazan_jobs/101"
        assert message.published_at.startswith("2026-")

    def test_foreign_updates_stay_in_queue(self, tmp_path: Path):
        """Сообщения из других чатов не теряются: остаются в состоянии."""
        state_path = tmp_path / "state.json"
        client = self._bot_client()
        source = TelegramBotSource(client, "123:ABC", state_path=state_path)
        resolved = source.resolve("@kazan_jobs")
        items = list(source.iter_items(resolved, limit=10))

        # Сообщение из личного чата не попало в выдачу
        assert all(item.external_id != "bot:424242:7" for item in items)

        state = json.loads(state_path.read_text(encoding="utf-8"))
        assert state["offset"] == 502
        pending_ids = [update["update_id"] for update in state["pending"]]
        assert pending_ids == [501]

    def test_offset_advances_between_runs(self, tmp_path: Path):
        state_path = tmp_path / "state.json"
        client = self._bot_client()
        source = TelegramBotSource(client, "123:ABC", state_path=state_path)
        resolved = source.resolve("@kazan_jobs")
        list(source.iter_items(resolved, limit=10))

        state = json.loads(state_path.read_text(encoding="utf-8"))
        assert state["offset"] == 502
        assert state["pending"] == [{"update_id": 501, "message": state["pending"][0]["message"]}]


class TestVKTargetParsing:
    @pytest.mark.parametrize(
        "target,owner_id,screen",
        [
            ("durov", 0, "durov"),
            ("vk.com/durov", 0, "durov"),
            ("https://vk.com/club1", -1, ""),
            ("public123", -123, ""),
            ("id5", 5, ""),
            ("-123", -123, ""),
            ("https://m.vk.ru/kinopoisk", 0, "kinopoisk"),
        ],
    )
    def test_parse(self, target, owner_id, screen):
        parsed = parse_vk_target(target)
        assert parsed.owner_id == owner_id
        assert parsed.screen_name == screen

    def test_wall_link(self):
        parsed = parse_vk_target("https://vk.com/wall-1_2")
        assert parsed.owner_id == -1


class TestVKOfficialSource:
    def _client_with(self, responses: dict[str, object]) -> HttpClient:
        """Подменяет транспорт: маршрутизация по методу из пути URL."""

        def handler(request: httpx.Request) -> httpx.Response:
            method = request.url.path.rsplit("/", 1)[-1]
            payload = responses.get(method)
            if payload is None:
                return httpx.Response(
                    200, json={"error": {"error_code": 3, "error_msg": f"unknown method {method}"}}
                )
            if callable(payload):
                payload = payload(request)
            return httpx.Response(200, json=payload)

        return make_client(handler)

    def _vk_client(self, **overrides: object) -> HttpClient:
        responses: dict[str, object] = {
            "utils.resolveScreenName": vk_fixture("resolve_screen_name"),
            "groups.getById": vk_fixture("groups_by_id"),
            "wall.get": vk_fixture("wall_get"),
            "wall.getComments": vk_fixture("wall_get_comments"),
        }
        responses.update(overrides)
        return self._client_with(responses)

    def test_resolve_and_collect(self):
        client = self._vk_client()
        source = VKOfficialSource(client, access_token="test_token")
        resolved = source.resolve("kazan_jobs")

        # Сообщество: owner_id отрицательный — так VK различает стены.
        assert resolved.key == "-1"
        assert resolved.title == "Работа в Казани"
        assert resolved.meta["screen_name"] == "kazan_jobs"
        assert resolved.meta["kind"] == "community"

        items = list(source.iter_items(resolved, limit=50))
        kinds = {item.kind for item in items}
        assert "bio" in kinds
        assert "post" in kinds
        assert "comment" in kinds

        post_text = " ".join(item.text for item in items if item.kind == "post")
        assert "+7 (917) 123-45-67" in post_text

        comment = next(item for item in items if item.kind == "comment")
        assert comment.author == "Иван Петров"

    def test_resolve_user_page(self):
        client = self._vk_client(
            **{
                "utils.resolveScreenName": vk_fixture("resolve_screen_name_user"),
                "groups.getById": vk_fixture("groups_by_id_empty"),
                "users.get": vk_fixture("users_get"),
            }
        )
        source = VKOfficialSource(client, access_token="test_token")
        resolved = source.resolve("ivan_petrov")

        # Пользовательская страница: owner_id положительный.
        assert resolved.key == "555"
        assert resolved.meta["kind"] == "user"
        assert resolved.title == "Иван Петров"

    def test_resolve_community_without_resolve_screen_name(self):
        """Сервисный ключ: utils.resolveScreenName недоступен (1051).

        Сообщество должно резолвиться через groups.getById.
        """
        client = self._vk_client(
            **{"utils.resolveScreenName": vk_fixture("error_profile_type")}
        )
        source = VKOfficialSource(client, access_token="service_token")
        resolved = source.resolve("kazan_jobs")

        assert resolved.key == "-1"
        assert resolved.meta["kind"] == "community"

    def test_resolve_user_via_users_get(self):
        """Пользовательская страница резолвится через users.get."""
        client = self._vk_client(
            **{
                "groups.getById": vk_fixture("error_profile_type"),
                "users.get": vk_fixture("users_get"),
            }
        )
        source = VKOfficialSource(client, access_token="service_token")
        resolved = source.resolve("ivan_petrov")

        assert resolved.key == "555"
        assert resolved.meta["kind"] == "user"

    def test_api_error_is_raised(self):
        client = self._vk_client(**{"groups.getById": vk_fixture("error_bad_token")})
        source = VKOfficialSource(client, access_token="bad")
        with pytest.raises(VKApiError) as exc:
            source.resolve("kazan_jobs")
        assert exc.value.code == 5

    def test_missing_token_error_is_raised(self):
        client = self._client_with({"groups.getById": vk_fixture("error_no_token")})
        with pytest.raises(ValueError):
            VKOfficialSource(client, access_token="")

    def test_missing_token_raises(self):
        client = make_client(lambda request: httpx.Response(200, json={}))
        with pytest.raises(ValueError):
            VKOfficialSource(client, access_token="")


class TestTelegramRelatedChats:
    """Связанные группы: участники и авторы сообщений о бренде."""

    @staticmethod
    def _source():
        # Telethon в тестах не нужен: методы работают с готовыми объектами.
        source = object.__new__(TelegramMTProtoSource)
        source._members = True
        source._members_scan = 100
        source._reactions_scan = 10
        source._bios_scan = 0
        source._global_search = True
        source._global_search_pages = 2
        source._id_contacts = True
        source._invite_entities = {}
        source.notes = []
        source._related_chats = True
        source._related_chats_max = 3
        source._related_members = 50
        source._related_seconds = 60
        source._related_cards = 60
        source._linked_groups = 25
        source._excluded_file = None
        source._origin = {}
        source._origin_url = {}
        return source

    @staticmethod
    def _chat(username: str = "finchat", chat_id: int = 5):
        from types import SimpleNamespace

        return SimpleNamespace(
            id=chat_id,
            title="Финансовый чат",
            username=username,
            broadcast=False,
            megagroup=True,
        )

    @staticmethod
    def _fake_client(user, second, message):
        from types import SimpleNamespace

        class FakeClient:
            def __init__(self):
                self.participants_calls: list[int | None] = []
                self._participants_page = 0

            async def __call__(self, request):
                name = type(request).__name__
                if name == "SearchRequest":
                    return SimpleNamespace(messages=[message], users=[user], chats=[])
                if name == "GetParticipantsRequest":
                    self.participants_calls.append(request.limit)
                    self._participants_page += 1
                    if self._participants_page > 1:
                        # Вторая страница пустая — список прочитан целиком.
                        return SimpleNamespace(users=[], participants=[])
                    return SimpleNamespace(
                        users=[user, second],
                        participants=[
                            SimpleNamespace(user_id=42),
                            SimpleNamespace(user_id=43),
                        ],
                    )
                if name == "GetFullChannelRequest":
                    return SimpleNamespace(
                        full_chat=SimpleNamespace(
                            participants_count=1000, linked_chat_id=0, about="", hidden=False
                        )
                    )
                raise AssertionError(f"неожиданный запрос: {name}")

            async def get_input_entity(self, entity):
                return "peer"

            async def get_participants(self, entity, limit=None):
                self.participants_calls.append(limit)
                return [user, second]

        return FakeClient()

    def test_excluded_slugs_normalize_names(self, tmp_path):
        path = tmp_path / "excluded.json"
        path.write_text(
            json.dumps({"tg": ["@BybitRussian", "https://t.me/chatdzotti/", "reportscompanies"]}),
            encoding="utf-8",
        )
        source = self._source()
        source._excluded_file = path
        assert source._excluded_slugs() == {"bybitrussian", "chatdzotti", "reportscompanies"}

    def test_related_chats_add_members_and_authors(self):
        import asyncio
        from types import SimpleNamespace

        pytest.importorskip("telethon")
        from telethon.tl import types

        source = self._source()
        user = SimpleNamespace(
            id=42, username="ivan", phone="", first_name="Иван", last_name="", bot=False, deleted=False
        )
        second = SimpleNamespace(
            id=43, username="", phone="", first_name="Пётр", last_name="", bot=False, deleted=False
        )
        message = SimpleNamespace(
            id=7,
            from_id=types.PeerUser(user_id=42),
            peer_id=types.PeerChannel(channel_id=5),
            message="Freedom Finance отзыв",
            entities=[],
        )
        source._client = self._fake_client(user, second, message)

        members: dict[str, object] = {}
        stats = asyncio.run(
            source._scan_related_chats(
                "FREEDOMFINANCE",
                related=[
                    {
                        "obj": self._chat(),
                        "id": 5,
                        "title": "Финансовый чат",
                        "username": "finchat",
                        "broadcast": False,
                        "megagroup": True,
                        "participants": 0,
                        "linked": 0,
                    }
                ],
                queries=["FREEDOM FINANCE"],
                members=members,
                target_id=1,
            )
        )

        # Автор сообщения о бренде и участник группы — оба попали в людей.
        assert stats["chats"] == 1
        assert stats["from_messages"] == 1
        assert stats["from_members"] == 1
        assert "42" in members and "43" in members
        # Откуда нашли человека — для выгрузки.
        assert source._origin["42"] == "Финансовый чат"
        assert source._origin_url["42"] == "https://t.me/finchat"

    def test_related_chats_skip_excluded_and_target(self, tmp_path):
        import asyncio
        from types import SimpleNamespace

        pytest.importorskip("telethon")
        from telethon.tl import types

        path = tmp_path / "excluded.json"
        path.write_text(json.dumps({"tg": ["@finchat"]}), encoding="utf-8")

        source = self._source()
        source._excluded_file = path
        user = SimpleNamespace(
            id=42, username="ivan", phone="", first_name="Иван", last_name="", bot=False, deleted=False
        )
        second = SimpleNamespace(
            id=43, username="", phone="", first_name="Пётр", last_name="", bot=False, deleted=False
        )
        message = SimpleNamespace(
            id=7,
            from_id=types.PeerUser(user_id=42),
            peer_id=types.PeerChannel(channel_id=5),
            message="Freedom Finance",
            entities=[],
        )
        source._client = self._fake_client(user, second, message)

        related = [
            {
                "obj": self._chat(),
                "id": 5,
                "title": "Финансовый чат",
                "username": "finchat",
                "broadcast": False,
                "megagroup": True,
                "participants": 0,
                "linked": 0,
            }
        ]
        members: dict[str, object] = {}
        stats = asyncio.run(
            source._scan_related_chats(
                "FREEDOMFINANCE",
                related=related,
                queries=["FREEDOM FINANCE"],
                members=members,
                target_id=1,
            )
        )
        assert stats["chats"] == 0
        assert members == {}

    def test_member_items_keep_origin(self):
        from types import SimpleNamespace

        source = self._source()
        source._origin = {"42": "Финансовый чат"}
        source._origin_url = {"42": "https://t.me/finchat"}
        items = source._member_items(
            {"42": SimpleNamespace(id=42, username="ivan", phone="", first_name="Иван", last_name="")},
            SimpleNamespace(),
            "FREEDOMFINANCE",
        )
        assert items[0].meta["origin_chat"] == "Финансовый чат"
        assert items[0].url == "https://t.me/finchat"


class TestTelegramChannelCoverage:
    """Покрытие канала-рассылки: привязанная группа, треды, флуд-паузы."""

    @staticmethod
    def _source():
        source = object.__new__(TelegramMTProtoSource)
        source._members = True
        source._members_scan = 100
        source._reactions_scan = 10
        source._bios_scan = 0
        source._global_search = True
        source._global_search_pages = 2
        source._id_contacts = True
        source._invite_entities = {}
        source.notes = []
        source._origin = {}
        source._origin_url = {}
        source._linked_members = 5000
        source._comment_threads = 10
        source._flood_wait_budget = 120
        source._flood_wait_spent = 0
        source._related_members = 100
        source._related_deadline = 0.0
        source._related_chats = True
        source._related_chats_max = 40
        source._related_cards = 60
        source._linked_groups = 25
        source._recommendations = 10
        source._search_query_limit = 12
        source._chat_reactions = True
        source._chat_reaction_budget = 100
        source._chat_reaction_deadline = 0.0
        source._related_comments = 5
        source._account_contacts_limit = 0
        source._top_contacts = 0
        source._excluded_file = None
        return source

    def test_flood_pause_waits_within_budget(self):
        import asyncio
        from types import SimpleNamespace

        source = self._source()
        source._flood_wait_budget = 60
        exc = SimpleNamespace(seconds=30)

        assert asyncio.run(source._flood_pause(exc)) is True
        assert source._flood_wait_spent == 30
        # Бюджет кончился — дальше ждать нельзя.
        assert asyncio.run(source._flood_pause(SimpleNamespace(seconds=45))) is False

    def test_flood_pause_skips_long_wait(self):
        import asyncio
        from types import SimpleNamespace

        source = self._source()
        assert asyncio.run(source._flood_pause(SimpleNamespace(seconds=600))) is False
        assert source._flood_wait_spent == 0

    def test_comment_threads_collect_senders(self):
        import asyncio
        from types import SimpleNamespace

        source = self._source()

        class FakeClient:
            def __init__(self):
                self.requested = []

            def iter_messages(self, chat, reply_to=None, limit=None):
                self.requested.append(reply_to)

                async def gen():
                    yield SimpleNamespace(
                        id=reply_to,
                        sender=SimpleNamespace(
                            id=7, username="petr", first_name="Пётр", bot=False, deleted=False
                        ),
                    )
                    yield SimpleNamespace(
                        id=reply_to,
                        sender=SimpleNamespace(
                            id=8, username="helper_bot", first_name="Бот", bot=False, deleted=False
                        ),
                    )

                return gen()

        client = FakeClient()
        source._client = client
        members = {}

        added = asyncio.run(
            source._scan_comment_threads(
                SimpleNamespace(), [101, 102], members, "БКС Chat", "https://t.me/bcs"
            )
        )

        # Комментатор добавлен, «бот» отброшен, два треда прочитаны.
        assert added == 1
        assert "7" in members
        assert source._origin["7"] == "БКС Chat"
        assert client.requested == [101, 102]

    def test_comment_threads_take_posts_across_history(self):
        import asyncio
        from types import SimpleNamespace

        source = self._source()
        source._comment_threads = 3
        seen = []

        class FakeClient:
            def iter_messages(self, chat, reply_to=None, limit=None):
                seen.append(reply_to)

                async def gen():
                    if False:
                        yield None

                return gen()

        source._client = FakeClient()
        members = {}

        asyncio.run(
            source._scan_comment_threads(
                SimpleNamespace(), list(range(1, 11)), members, "БКС Chat"
            )
        )

        # Посты отбираются шагом по всей истории, а не только свежие.
        assert seen == [1, 4, 7]

    def test_linked_chat_scans_members_and_threads(self):
        import asyncio
        from types import SimpleNamespace

        source = self._source()
        calls = {}

        async def fake_messages(*args, **kwargs):
            calls["messages"] = True
            return 0

        async def fake_members(chat, members, title, url="", limit=None):
            calls["members"] = limit
            members["11"] = SimpleNamespace(
                id=11, username="m", first_name="М", bot=False, deleted=False
            )
            return 1

        async def fake_recent(chat, members, title, url="", reacted=None):
            calls["recent"] = True
            return 0

        async def fake_threads(chat, posts, members, title, url="", deadline=None):
            calls["threads"] = list(posts)
            members["12"] = SimpleNamespace(
                id=12, username="t", first_name="Т", bot=False, deleted=False
            )
            return 1

        source._scan_messages = fake_messages
        source._scan_chat_members = fake_members
        source._scan_chat_recent = fake_recent
        source._scan_comment_threads = fake_threads

        class FakeClient:
            async def get_entity(self, entity_id):
                return SimpleNamespace(id=entity_id, username="bcs_chat", broadcast=False)

        source._client = FakeClient()
        members = {}

        found = asyncio.run(
            source._scan_linked_chat(
                555,
                "bcs_world_of_investments",
                limit=100,
                scan=100,
                rows=[],
                members=members,
                reacted=[],
                polls=[],
                posts=[1, 2, 3],
            )
        )

        # Список участников привязанной группы берётся по своему бюджету,
        # треды комментариев — по id постов канала.
        assert calls["members"] == 5000
        assert calls["threads"] == [1, 2, 3]
        assert found == 2
        assert set(members) == {"11", "12"}

    def test_fetch_participants_pages_and_survives_flood(self):
        import asyncio
        from types import SimpleNamespace

        pytest.importorskip("telethon")
        from telethon.errors import FloodWaitError

        source = self._source()
        source._flood_wait_budget = 60
        pages = [
            SimpleNamespace(
                users=[SimpleNamespace(id=1, first_name="А")],
                participants=[SimpleNamespace(user_id=1)],
            ),
            SimpleNamespace(
                users=[SimpleNamespace(id=2, first_name="Б")],
                participants=[SimpleNamespace(user_id=2)],
            ),
        ]
        state = {"page": 0, "offsets": [], "flooded": False}

        class FakeClient:
            async def get_input_entity(self, chat):
                return chat

            async def __call__(self, request):
                state["offsets"].append(request.offset)
                if not state["flooded"]:
                    state["flooded"] = True
                    raise FloodWaitError(request=None, capture=1)
                if state["page"] >= len(pages):
                    return SimpleNamespace(users=[], participants=[])
                page = pages[state["page"]]
                state["page"] += 1
                return page

        source._client = FakeClient()
        users = asyncio.run(source._fetch_participants(SimpleNamespace(), 10))

        # Флуд-пауза переждана, страницы дочитаны со смещением по offset.
        assert [user.id for user in users] == [1, 2]
        assert state["offsets"] == [0, 0, 1, 2]

    def test_prefix_search_skipped_when_member_list_hidden(self):
        """В группе со скрытым списком поиск по букве не даёт ничего."""
        import asyncio
        from types import SimpleNamespace

        source = self._source()
        calls = {"prefix": 0}

        async def fake_prefix(chat, members, title, url, limit):
            calls["prefix"] += 1
            return 0

        source._scan_members_by_prefix = fake_prefix
        source._fetch_participants = lambda chat, limit: asyncio.sleep(
            0, result=[]
        )

        asyncio.run(
            source._scan_chat_members(
                SimpleNamespace(), {}, "Скрытая группа", hidden=True
            )
        )
        assert calls["prefix"] == 0

    def test_prefix_search_used_when_list_open(self):
        """С открытым списком добираем участников поиском по букве."""
        import asyncio
        from types import SimpleNamespace

        source = self._source()
        calls = {"prefix": 0}

        async def fake_prefix(chat, members, title, url, limit):
            calls["prefix"] += 1
            return 0

        source._scan_members_by_prefix = fake_prefix
        source._fetch_participants = lambda chat, limit: asyncio.sleep(
            0, result=[]
        )

        asyncio.run(
            source._scan_chat_members(
                SimpleNamespace(), {}, "Открытая группа", hidden=False
            )
        )
        assert calls["prefix"] == 1

    def test_related_candidates_rank_by_brand_hits(self):
        """Карточки запрашиваются у чатов, где бренд упоминается чаще."""
        import asyncio
        from types import SimpleNamespace

        pytest.importorskip("telethon")

        source = self._source()
        source._related_cards = 1
        asked: list[int] = []

        async def fake_full_chats(items):
            asked.extend(int(item["id"]) for item in items)
            return {
                int(item["id"]): SimpleNamespace(
                    participants_count=500, participants_hidden=False, linked_chat_id=0
                )
                for item in items
            }

        source._full_chats = fake_full_chats

        related = [
            {
                "obj": SimpleNamespace(id=1),
                "id": 1,
                "title": "Мало упоминаний",
                "username": "a",
                "broadcast": False,
                "megagroup": True,
                "participants": 0,
                "linked": 0,
                "hits": 1,
            },
            {
                "obj": SimpleNamespace(id=2),
                "id": 2,
                "title": "Много упоминаний",
                "username": "b",
                "broadcast": False,
                "megagroup": True,
                "participants": 0,
                "linked": 0,
                "hits": 50,
            },
        ]

        result = asyncio.run(source._related_candidates(related, set(), 99))

        # Карточка спрашивается только у самого релевантного чата.
        assert asked == [2]
        assert [item["id"] for item in result] == [2]

    def test_linked_groups_of_related_channels(self):
        """Группы обсуждений связанных каналов — новый источник людей."""
        import asyncio
        from types import SimpleNamespace

        pytest.importorskip("telethon")

        source = self._source()
        source._linked_groups = 5
        source._related_seconds = 60

        async def fake_full_chats(items):
            return {
                int(item["id"]): SimpleNamespace(
                    participants_count=1000,
                    participants_hidden=False,
                    linked_chat_id=777,
                )
                for item in items
            }

        source._full_chats = fake_full_chats

        async def fake_recent(chat, members, title, url="", reacted=None):
            members["55"] = SimpleNamespace(
                id=55, username="u", first_name="У", bot=False, deleted=False
            )
            source._origin.setdefault("55", title)
            return 1

        async def fake_members(chat, members, title, url="", limit=None, hidden=False):
            members["66"] = SimpleNamespace(
                id=66, username="v", first_name="В", bot=False, deleted=False
            )
            source._origin.setdefault("66", title)
            return 1

        source._scan_chat_recent = fake_recent
        source._scan_chat_members = fake_members

        class FakeClient:
            async def get_entity(self, entity_id):
                return SimpleNamespace(
                    id=entity_id,
                    title="БКС Экспресс Chat",
                    username="bcs_express_chat",
                    broadcast=False,
                    megagroup=True,
                )

        source._client = FakeClient()

        related = [
            {
                "obj": SimpleNamespace(id=3),
                "id": 3,
                "title": "БКС Экспресс",
                "username": "bcs_express",
                "broadcast": True,
                "megagroup": False,
                "participants": 0,
                "linked": 0,
                "hits": 9,
            }
        ]
        members: dict[str, object] = {}
        stats = asyncio.run(
            source._scan_linked_groups_of_related(related, members, ["БКС"])
        )

        assert stats["groups"] == 1
        assert stats["people"] == 2
        assert set(members) == {"55", "66"}
        assert source._origin["55"] == "БКС Экспресс Chat"

    def test_channel_recommendations_used(self):
        """Похожие каналы Telegram — ещё один источник групп обсуждений."""
        import asyncio
        from types import SimpleNamespace

        pytest.importorskip("telethon")

        source = self._source()
        source._linked_groups = 5
        source._related_seconds = 60

        async def fake_full_chats(items):
            return {
                int(item["id"]): SimpleNamespace(
                    participants_count=1000,
                    participants_hidden=False,
                    linked_chat_id=777,
                )
                for item in items
            }

        source._full_chats = fake_full_chats

        async def fake_recent(chat, members, title, url="", reacted=None):
            return 0

        async def fake_members(chat, members, title, url="", limit=None, hidden=False):
            return 0

        source._scan_chat_recent = fake_recent
        source._scan_chat_members = fake_members

        recommended = SimpleNamespace(
            id=9, title="СберИнвестиции", username="SberInvestments", broadcast=True
        )

        class FakeClient:
            async def __call__(self, request):
                if type(request).__name__ == "GetChannelRecommendationsRequest":
                    return SimpleNamespace(chats=[recommended])
                raise AssertionError("неожиданный запрос")

            async def get_entity(self, entity_id):
                return SimpleNamespace(
                    id=entity_id,
                    title="Чат",
                    username="chat",
                    broadcast=False,
                    megagroup=True,
                )

        source._client = FakeClient()
        members: dict[str, object] = {}
        stats = asyncio.run(
            source._scan_linked_groups_of_related([], members, ["БКС"], target=object())
        )

        # Канал из рекомендаций дал группу обсуждения.
        assert stats["channels"] == 1
        assert stats["groups"] == 1

    def test_reaction_users_collected_from_chat(self):
        """Реакторы в связанном чате — отдельные люди, которых нет в списке."""
        import asyncio
        from types import SimpleNamespace

        pytest.importorskip("telethon")

        source = self._source()
        requested: list[int] = []

        class FakeClient:
            async def get_input_entity(self, chat):
                return chat

            async def __call__(self, request):
                requested.append(request.id)
                return SimpleNamespace(
                    users=[
                        SimpleNamespace(
                            id=77, username="r", first_name="Р", bot=False, deleted=False
                        )
                    ],
                    next_offset=None,
                )

        source._client = FakeClient()
        members: dict[str, object] = {}

        added = asyncio.run(
            source._chat_reaction_users(
                SimpleNamespace(), [(12, 501)], members, "Финансовый чат", "https://t.me/fin"
            )
        )

        assert added == 1
        assert "77" in members
        assert requested == [501]
        assert source._origin["77"] == "Финансовый чат"

    def test_related_chat_counts_reaction_users(self):
        """Реакторы попадают в статистику обхода связанных чатов."""
        import asyncio
        from types import SimpleNamespace

        pytest.importorskip("telethon")

        source = self._source()
        source._related_chats_max = 1
        source._related_seconds = 60

        async def fake_candidates(related, excluded, target_id):
            return [
                {
                    "obj": SimpleNamespace(id=4),
                    "id": 4,
                    "title": "Финансовый чат",
                    "username": "fin",
                    "broadcast": False,
                    "participants": 500,
                    "hidden": False,
                    "hits": 3,
                }
            ]

        async def fake_authors(chat, queries, members, title, url=""):
            return 0

        async def fake_recent(chat, members, title, url="", reacted=None):
            if reacted is not None:
                reacted.append((5, 42))
            return 0

        async def fake_reactions(chat, message_ids, members, title, url=""):
            members["88"] = SimpleNamespace(
                id=88, username="w", first_name="В", bot=False, deleted=False
            )
            return 1

        async def fake_members(chat, members, title, url="", limit=None, hidden=False):
            return 0

        source._related_candidates = fake_candidates
        source._scan_chat_authors = fake_authors
        source._scan_chat_recent = fake_recent
        source._chat_reaction_users = fake_reactions
        source._scan_chat_members = fake_members

        members: dict[str, object] = {}
        stats = asyncio.run(
            source._scan_related_chats(
                "bcs_world_of_investments",
                related=[{"id": 4}],
                queries=["БКС"],
                members=members,
                target_id=1,
            )
        )

        assert stats["from_reactions"] == 1
        assert stats["people"] == 1
        assert "88" in members

    def test_related_comment_threads_collect_commenters(self):
        """Комментаторы под постами смежных каналов — тоже люди."""
        import asyncio
        from types import SimpleNamespace

        pytest.importorskip("telethon")

        source = self._source()
        source._related_comments = 2
        source._related_deadline = time.monotonic() + 60

        class FakeClient:
            def iter_messages(self, chat, reply_to=None, limit=None):
                async def gen():
                    for message_id in (901, 902, 903):
                        yield SimpleNamespace(id=message_id, message="пост")

                return gen()

            async def get_entity(self, entity_id):
                return SimpleNamespace(
                    id=entity_id,
                    title="БКС Экспресс Chat",
                    username="bcs_express_chat",
                    broadcast=False,
                    megagroup=True,
                )

        source._client = FakeClient()

        async def fake_threads(linked, posts, members, title, url="", deadline=None):
            members["99"] = SimpleNamespace(
                id=99, username="c", first_name="Ц", bot=False, deleted=False
            )
            source._origin.setdefault("99", title)
            return 1

        source._scan_comment_threads = fake_threads

        groups = [
            (
                {
                    "obj": SimpleNamespace(id=3),
                    "id": 3,
                    "title": "БКС Экспресс",
                    "username": "bcs_express",
                },
                777,
            )
        ]
        members: dict[str, object] = {}

        added = asyncio.run(source._scan_related_comment_threads(groups, members))

        assert added == 1
        assert "99" in members
        assert source._origin["99"] == "БКС Экспресс Chat"

    def test_account_contacts_only_when_enabled(self):
        """Контакты аккаунта — отдельный источник, по умолчанию выключен."""
        import asyncio
        from types import SimpleNamespace

        pytest.importorskip("telethon")

        source = self._source()

        class FakeClient:
            async def __call__(self, request):
                return SimpleNamespace(
                    users=[
                        SimpleNamespace(
                            id=101,
                            username="friend",
                            first_name="Друг",
                            bot=False,
                            deleted=False,
                        )
                    ]
                )

        source._client = FakeClient()

        # Выключено — ничего не берём.
        members: dict[str, object] = {}
        assert asyncio.run(source._account_contacts(members)) == 0
        assert members == {}

        # Включено — контакты аккаунта попадают в сбор.
        source._account_contacts_limit = 10
        members = {}
        assert asyncio.run(source._account_contacts(members)) == 1
        assert "101" in members
        assert source._origin["101"] == "Контакты аккаунта"

    def test_progress_hint_reports_stage_and_people(self):
        """Живой прогресс: приложение видит этап и число найденных людей."""
        from types import SimpleNamespace

        source = self._source()
        members = {
            "1": SimpleNamespace(id=1),
            "2": SimpleNamespace(id=2),
        }

        source._set_progress("связанные группы", members, [])

        assert source.progress["stage"] == "связанные группы"
        assert source.progress["contacts"] == 2
        assert source.progress["sources"] == 1

    def test_search_queries_include_handle_and_brand(self):
        """Запросы глобального поиска: адрес канала и бренд из описания."""
        source = self._source()

        queries = source._search_queries(
            "БКС — мир инвестиций", "bcs_world_of_investments", "Про бренд БКС Экспресс"
        )

        assert "bcs_world_of_investments" in queries
        assert len(queries) > 1
        # Сколько запросов делаем — настраивается (CH_TG_SEARCH_QUERIES).
        assert len(queries[: source._search_query_limit]) <= source._search_query_limit


class TestParticipantsBudget:
    """Бюджет времени на чтение списка участников настраивается."""

    def test_participants_seconds_from_constructor(self):
        source = TelegramMTProtoSource(api_id=1, api_hash="x", participants_seconds=3600)
        assert source._participants_seconds == 3600

    def test_participants_seconds_has_floor(self):
        """Слишком малый бюджет игнорируется: иначе цикл выродится в нулевой."""
        source = TelegramMTProtoSource(api_id=1, api_hash="x", participants_seconds=1)
        assert source._participants_seconds >= 60

    def test_fetch_participants_respects_instance_budget(self):
        """Дедлайн чтения списка берётся из настройки, а не из константы."""
        import asyncio
        from types import SimpleNamespace

        class FakeClient:
            def get_input_entity(self, chat):
                return chat

            def __call__(self, *args, **kwargs):
                raise AssertionError("запрос не должен уходить при исчерпанном бюджете")

        source = object.__new__(TelegramMTProtoSource)
        source._participants_seconds = 0
        source._flood_wait_budget = 0
        source._flood_wait_spent = 0
        source.notes = []
        source._client = FakeClient()

        assert asyncio.run(source._fetch_participants(SimpleNamespace(), 100)) == []


class TestFloodWaitBudget:
    """Бюджет ожидания при флуд-паузах Telegram."""

    @staticmethod
    def _source():
        source = object.__new__(TelegramMTProtoSource)
        source._flood_wait_budget = 3600
        source._flood_wait_spent = 0
        source._max_flood_wait = 900
        source.notes = []
        return source

    def test_budget_resets_between_runs(self):
        """Долгий прогон не должен выбирать терпение следующего."""
        source = self._source()
        source._flood_wait_spent = 3600
        source.reset_run_budget()
        assert source._flood_wait_spent == 0

    def test_long_pause_is_waited_out(self, monkeypatch):
        """Пауза длиннее 120 с ждётся, если настройка это разрешает."""
        import asyncio

        slept = []

        async def fake_sleep(seconds):
            slept.append(seconds)

        monkeypatch.setattr(asyncio, "sleep", fake_sleep)

        class FakeFlood:
            seconds = 300

        source = self._source()
        assert asyncio.run(source._flood_pause(FakeFlood())) is True
        assert slept == [300]
        assert source._flood_wait_spent == 300

    def test_pause_longer_than_limit_is_refused(self, monkeypatch):
        """Пауза длиннее настроенного максимума — этап завершается."""
        import asyncio

        async def fake_sleep(seconds):
            raise AssertionError("ждать нельзя")

        monkeypatch.setattr(asyncio, "sleep", fake_sleep)

        class FakeFlood:
            seconds = 1000

        source = self._source()
        assert asyncio.run(source._flood_pause(FakeFlood())) is False
        assert source._flood_wait_spent == 0

    def test_budget_exhaustion_stops_waiting(self, monkeypatch):
        """Исчерпанный бюджет ожидания больше не растягивает прогон."""
        import asyncio

        async def fake_sleep(seconds):
            raise AssertionError("ждать нельзя")

        monkeypatch.setattr(asyncio, "sleep", fake_sleep)

        class FakeFlood:
            seconds = 120

        source = self._source()
        source._flood_wait_spent = 3600
        assert asyncio.run(source._flood_pause(FakeFlood())) is False
