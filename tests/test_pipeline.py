"""Тесты хранилища, пайплайна и экспорта."""

from __future__ import annotations

import csv
import json
from pathlib import Path

import httpx
import pytest

from contact_harvester.engine import extract_contacts
from contact_harvester.exporters import export, export_csv, export_json, export_xlsx
from contact_harvester.models import Contact, Hit, RawItem, Source
from contact_harvester.pipeline import Collector, enrich_contact, is_suppressed, load_suppressions
from contact_harvester.sources.telegram import TelegramWebSource
from contact_harvester.storage import Storage

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture()
def storage(tmp_path: Path) -> Storage:
    store = Storage(tmp_path / "contacts.db")
    yield store
    store.close()


def make_telegram_source(html: str) -> TelegramWebSource:
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=html)))
    source = TelegramWebSource.__new__(TelegramWebSource)
    source.client = client  # type: ignore[assignment]
    source.platform = "telegram"
    return source


class TestStorage:
    def test_source_upsert_is_idempotent(self, storage: Storage):
        source = Source(platform="telegram", key="durov", title="Дюров")
        first = storage.upsert_source(source)
        second = storage.upsert_source(source)
        assert first == second

    def test_item_dedup_by_fingerprint(self, storage: Storage):
        item = RawItem(
            platform="telegram",
            source_key="durov",
            external_id="durov/1",
            text="Пишите @durov",
        )
        storage.upsert_source(Source(platform="telegram", key="durov"))
        assert not storage.item_exists(item.fingerprint)
        storage.add_item(item, "telegram:durov")
        assert storage.item_exists(item.fingerprint)

    def test_contact_dedup_keeps_max_score(self, storage: Storage):
        low = Contact(kind="phone", value="+79171234567", normalized="+79171234567", score=0.5)
        high = Contact(kind="phone", value="+79171234567", normalized="+79171234567", score=0.9)
        storage.upsert_contact(low)
        storage.upsert_contact(high)
        contacts = storage.list_contacts(kinds=["phone"])
        assert len(contacts) == 1
        assert contacts[0]["score"] == pytest.approx(0.9)

    def test_occurrences_incremented(self, storage: Storage):
        source = Source(platform="telegram", key="durov")
        storage.upsert_source(source)
        contact = Contact(kind="phone", value="+79171234567", normalized="+79171234567", score=0.9)
        for index in (1, 2):
            item = RawItem(
                platform="telegram",
                source_key="durov",
                external_id=f"durov/{index}",
                text="+7 917 123 45 67",
            )
            item_id = storage.add_item(item, source.uid)
            contact_id = storage.upsert_contact(contact)
            assert storage.link_contact(contact_id, item_id, "", 0.9)
        contacts = storage.list_contacts(kinds=["phone"])
        assert contacts[0]["occurrences"] == 2

    def test_list_hits_joins_sources(self, storage: Storage):
        source = Source(platform="telegram", key="durov", title="Дюров")
        storage.upsert_source(source)
        item = RawItem(
            platform="telegram",
            source_key="durov",
            external_id="durov/1",
            text="Пишите @durov",
            url="https://t.me/durov/1",
        )
        item_id = storage.add_item(item, source.uid)
        contact = Contact(kind="telegram", value="@durov", normalized="@durov", score=0.6)
        contact_id = storage.upsert_contact(contact)
        storage.link_contact(contact_id, item_id, "контекст", 0.6)

        hits = storage.list_hits()
        assert len(hits) == 1
        assert hits[0]["source_title"] == "Дюров"
        assert hits[0]["item_url"] == "https://t.me/durov/1"

    def test_min_score_filter(self, storage: Storage):
        storage.upsert_contact(
            Contact(kind="website", value="https://a.ru", normalized="https://a.ru", score=0.2)
        )
        storage.upsert_contact(
            Contact(kind="phone", value="+79171234567", normalized="+79171234567", score=0.9)
        )
        assert len(storage.list_contacts(min_score=0.5)) == 1
        assert len(storage.list_contacts()) == 2

    def test_kind_filter(self, storage: Storage):
        storage.upsert_contact(
            Contact(kind="website", value="https://a.ru", normalized="https://a.ru", score=0.2)
        )
        storage.upsert_contact(
            Contact(kind="phone", value="+79171234567", normalized="+79171234567", score=0.9)
        )
        assert len(storage.list_contacts(kinds=["phone"])) == 1

    def test_stats(self, storage: Storage):
        storage.upsert_contact(
            Contact(kind="phone", value="+79171234567", normalized="+79171234567", score=0.9)
        )
        stats = storage.stats()
        assert stats["contacts"] == 1
        assert stats["by_kind"]["phone"] == 1


class TestPipeline:
    def test_collect_from_fixture(self, storage: Storage):
        html = (FIXTURES / "tg_preview.html").read_text(encoding="utf-8")
        source = make_telegram_source(html)
        collector = Collector(storage)

        stats, resolved = collector.collect_source(source, "t.me/kazan_jobs", limit=50)

        assert resolved.key == "kazan_jobs"
        assert stats.items_seen == 3
        assert stats.contacts_found > 0

        contacts = storage.list_contacts()
        values = {c["normalized"] for c in contacts}
        assert "+79171234567" in values
        assert "job@example.com" in values
        assert "@hr_manager_kzn" in values

    def test_second_run_skips_existing(self, storage: Storage):
        html = (FIXTURES / "tg_preview.html").read_text(encoding="utf-8")
        source = make_telegram_source(html)
        collector = Collector(storage)

        collector.collect_source(source, "t.me/kazan_jobs", limit=50)
        second, _ = collector.collect_source(source, "t.me/kazan_jobs", limit=50)

        assert second.items_new == 0
        assert second.contacts_found == 0

    def test_no_skip_option_reprocesses(self, storage: Storage):
        html = (FIXTURES / "tg_preview.html").read_text(encoding="utf-8")
        source = make_telegram_source(html)
        collector = Collector(storage)

        collector.collect_source(source, "t.me/kazan_jobs", limit=50)
        second, _ = collector.collect_source(source, "t.me/kazan_jobs", limit=50, skip_existing=False)
        assert second.contacts_found > 0

    def test_min_score_filters_contacts(self, storage: Storage):
        html = (FIXTURES / "tg_preview.html").read_text(encoding="utf-8")
        source = make_telegram_source(html)
        collector = Collector(storage, min_score=0.99)

        stats, _ = collector.collect_source(source, "t.me/kazan_jobs", limit=50)
        assert stats.contacts_found == 0

    def test_suppression_list_excludes_contacts(self, storage: Storage):
        html = (FIXTURES / "tg_preview.html").read_text(encoding="utf-8")
        source = make_telegram_source(html)
        collector = Collector(storage, suppressions={"+79171234567"})

        collector.collect_source(source, "t.me/kazan_jobs", limit=50)
        values = {c["normalized"] for c in storage.list_contacts()}
        assert "+79171234567" not in values
        assert "job@example.com" in values

    def test_error_does_not_break_whole_run(self, storage: Storage):
        class Broken:
            platform = "telegram"

            def resolve(self, target):
                raise RuntimeError("boom")

            def iter_items(self, source, limit=10):
                return iter(())

        collector = Collector(storage)
        stats = collector.collect_many(Broken(), ["t.me/broken"])
        assert len(stats.errors) == 1
        assert "boom" in stats.errors[0]


class TestSuppression:
    def test_load_suppressions(self, tmp_path: Path):
        path = tmp_path / "suppress.txt"
        path.write_text("# комментарий\n+79171234567\n@durov\n", encoding="utf-8")
        values = load_suppressions(path)
        assert values == {"+79171234567", "@durov"}

    def test_is_suppressed_variants(self):
        suppressions = {"+79171234567", "@durov"}
        assert is_suppressed("+79171234567", suppressions)
        assert is_suppressed("@durov", suppressions)
        assert is_suppressed("durov", suppressions)
        assert not is_suppressed("+79990000000", suppressions)


class TestDotenv:
    """Загрузчик .env: без BOM, с BOM (Windows) и с кавычками."""

    def test_plain_env(self, tmp_path: Path):
        from contact_harvester.config import load_dotenv

        path = tmp_path / ".env"
        path.write_text("CH_VK_ACCESS_TOKEN=abc123\n# комментарий\n\nCH_RATE_LIMIT=2.5\n", encoding="utf-8")
        values = load_dotenv(path)
        assert values["CH_VK_ACCESS_TOKEN"] == "abc123"
        assert values["CH_RATE_LIMIT"] == "2.5"

    def test_env_with_bom(self, tmp_path: Path):
        """Файл с BOM (Notepad, PowerShell 5.1) — первый ключ обязан читаться."""
        from contact_harvester.config import load_dotenv

        path = tmp_path / ".env"
        path.write_text(
            "CH_VK_ACCESS_TOKEN=abc123\nCH_RATE_LIMIT=2.5\n",
            encoding="utf-8-sig",
        )
        values = load_dotenv(path)
        assert values["CH_VK_ACCESS_TOKEN"] == "abc123"
        assert values["CH_RATE_LIMIT"] == "2.5"

    def test_quoted_values(self, tmp_path: Path):
        from contact_harvester.config import load_dotenv

        path = tmp_path / ".env"
        path.write_text('CH_VK_ACCESS_TOKEN="vk1.a.b"\n', encoding="utf-8")
        assert load_dotenv(path)["CH_VK_ACCESS_TOKEN"] == "vk1.a.b"

    def test_config_reads_token_from_env_file(self, tmp_path: Path, monkeypatch):
        from contact_harvester.config import load_config

        monkeypatch.delenv("CH_VK_ACCESS_TOKEN", raising=False)
        path = tmp_path / ".env"
        path.write_text("CH_VK_ACCESS_TOKEN=vk1.test.value\n", encoding="utf-8-sig")
        cfg = load_config(path)
        assert cfg.vk_token == "vk1.test.value"


class TestExporters:
    def _sample(self):
        contacts = [
            {
                "kind": "phone",
                "normalized": "+79171234567",
                "value": "+7 (917) 123-45-67",
                "display": "+7 917 123-45-67",
                "score": 0.88,
                "name": "Иван Петров",
                "platform": "telegram",
                "occurrences": 2,
                "first_seen": "2026-11-20T09:15:00+00:00",
                "last_seen": "2026-11-21T09:15:00+00:00",
            }
        ]
        hits = [
            {
                "kind": "phone",
                "value": "+7 (917) 123-45-67",
                "display": "+7 917 123-45-67",
                "score": 0.88,
                "name": "Иван Петров",
                "platform": "telegram",
                "source_platform": "telegram",
                "source_key": "kazan_jobs",
                "source_title": "Работа в Казани",
                "source_url": "https://t.me/kazan_jobs",
                "item_kind": "message",
                "item_url": "https://t.me/kazan_jobs/101",
                "author": "Работа в Казани",
                "published_at": "2026-11-20T09:15:00+00:00",
                "context": "Звоните: +7 (917) 123-45-67",
                "text": "Требуется менеджер",
            }
        ]
        return contacts, hits

    def test_export_csv(self, tmp_path: Path):
        contacts, hits = self._sample()
        paths = export_csv(tmp_path / "out.csv", contacts, hits)
        assert len(paths) == 2
        with paths[0].open(encoding="utf-8-sig") as handle:
            rows = list(csv.DictReader(handle))
        assert rows[0]["normalized"] == "+79171234567"

    def test_export_json(self, tmp_path: Path):
        contacts, hits = self._sample()
        path = export_json(tmp_path / "out.json", contacts, hits)
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["contacts"][0]["kind"] == "phone"
        assert len(data["hits"]) == 1

    def test_export_xlsx(self, tmp_path: Path):
        contacts, hits = self._sample()
        path = export_xlsx(tmp_path / "out.xlsx", contacts, hits)
        assert path.is_file()
        from openpyxl import load_workbook

        workbook = load_workbook(path)
        assert "Контакты" in workbook.sheetnames
        assert "Найденные места" in workbook.sheetnames
        assert workbook["Контакты"].max_row == 2

    def test_export_auto_detects_format(self, tmp_path: Path):
        contacts, hits = self._sample()
        paths = export(tmp_path / "auto.xlsx", contacts, hits)
        assert paths[0].suffix == ".xlsx"
        paths = export(tmp_path / "auto.json", contacts, hits)
        assert paths[0].suffix == ".json"

    def test_technical_columns_are_not_exported(self, tmp_path: Path):
        """score, occurrences и source_count в выгрузку не попадают."""
        contacts, hits = self._sample()
        dropped = {"score", "occurrences", "source_count"}

        paths = export_csv(tmp_path / "out.csv", contacts, hits)
        with paths[0].open(encoding="utf-8-sig") as handle:
            reader = csv.DictReader(handle)
            assert not (dropped & set(reader.fieldnames or []))
            assert (reader.fieldnames or []) == [
                "kind", "normalized", "display", "name", "platform",
                "tg_username", "tg_user_id", "company", "website",
                "source_titles", "origin_chats", "first_seen", "last_seen",
            ]

        path = export_json(tmp_path / "out.json", contacts, hits)
        data = json.loads(path.read_text(encoding="utf-8"))
        assert not (dropped & set(data["contacts"][0]))
        assert not (dropped & set(data["hits"][0]))

        path = export_xlsx(tmp_path / "out.xlsx", contacts, hits)
        from openpyxl import load_workbook

        workbook = load_workbook(path)
        header = [cell.value for cell in workbook["Контакты"][1]]
        assert not (dropped & set(header))
        hits_header = [cell.value for cell in workbook["Найденные места"][1]]
        assert "score" not in hits_header


class TestEngineIntegration:
    def test_extract_from_real_world_text(self):
        text = (
            "Вакансия менеджера. Звоните: +7 (917) 123-45-67 или пишите "
            "@hr_manager_kzn. Почта hr@example.ru. Сайт: https://kazan-jobs.ru"
        )
        contacts = extract_contacts(text, platform="telegram")
        kinds = {c.kind for c in contacts}
        assert {"phone", "telegram", "email", "website"} <= kinds


class TestContactExtraFields:
    """Новые поля карточки: Telegram-ник, id, компания и сайт."""

    def test_storage_saves_extra_columns(self, storage: Storage):
        contact = Contact(
            kind="phone",
            value="+79171234567",
            normalized="+79171234567",
            score=0.6,
            meta={
                "tg_username": "hr_manager",
                "tg_user_id": "777000",
                "company": "ООО Ромашка",
                "website": "https://romashka.pro",
            },
        )
        contact_id = storage.upsert_contact(contact)
        row = next(r for r in storage.list_contacts() if r["id"] == contact_id)
        assert row["tg_username"] == "hr_manager"
        assert row["tg_user_id"] == "777000"
        assert row["company"] == "ООО Ромашка"
        assert row["website"] == "https://romashka.pro"

    def test_storage_migrates_old_database(self, tmp_path: Path):
        import sqlite3

        db_path = tmp_path / "old.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "CREATE TABLE contacts (id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, "
            "normalized TEXT NOT NULL, value TEXT NOT NULL, display TEXT DEFAULT '', "
            "score REAL DEFAULT 0, name TEXT DEFAULT '', platform TEXT DEFAULT '', "
            "occurrences INTEGER DEFAULT 0, meta TEXT DEFAULT '{}', "
            "first_seen TEXT NOT NULL, last_seen TEXT NOT NULL)"
        )
        conn.commit()
        conn.close()

        store = Storage(str(db_path))
        try:
            columns = {
                row["name"]
                for row in store.conn.execute("PRAGMA table_info(contacts)").fetchall()
            }
            assert {"tg_username", "tg_user_id", "company", "website"} <= columns
        finally:
            store.close()

    def test_enrich_uses_author_data(self):
        contact = Contact(kind="phone", value="+79171234567", normalized="+79171234567")
        item = RawItem(
            platform="telegram",
            source_key="chat",
            external_id="1",
            text="",
            meta={
                "author_username": "hr_manager",
                "author_id": "777000",
                "company": "ООО Ромашка",
                "website": "https://romashka.pro",
            },
        )
        enrich_contact(contact, item, Source(platform="telegram", key="chat"))
        assert contact.meta["tg_username"] == "hr_manager"
        assert contact.meta["tg_user_id"] == "777000"
        assert contact.meta["company"] == "ООО Ромашка"
        assert contact.meta["website"] == "https://romashka.pro"

    def test_enrich_keeps_username_of_telegram_contact(self):
        contact = Contact(
            kind="telegram",
            value="@durov",
            normalized="@durov",
            meta={"tg_username": "durov"},
        )
        item = RawItem(
            platform="telegram",
            source_key="chat",
            external_id="1",
            text="",
            meta={"author_username": "someone_else"},
        )
        enrich_contact(contact, item, Source(platform="telegram", key="chat"))
        assert contact.meta["tg_username"] == "durov"
