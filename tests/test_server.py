"""Сервер Mini App: статус не читает базы, повторный запуск не зависает.

Эти проверки закрывают дефекты, из-за которых телефон показывал
«Failed to fetch»:

  * каждый опрос /api/status читал общую базу (десятки мегабайт) — на
    загруженной машине ответ занимал десятки секунд;
  * повторный запуск сбора отвечал «Парсинг уже идёт» из-под уже взятой
    блокировки и не отвечал вовсе.

Отдельно проверяется подпись Telegram.WebApp.initData: по ней сервер решает,
кому из пользователей бот присылает выгрузку.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

import serve_miniapp as sm  # noqa: E402

LAST = {
    "contacts": 5,
    "sources": 2,
    "items": 30,
    "links": 9,
    "by_platform": [{"platform": "telegram", "count": 2}],
    "top_chats": [{"title": "Чат", "key": "chat", "count": 5}],
    "at": "2026-01-01T00:00:00",
}
TOTALS = {"contacts": 100, "sources": 10, "items": 500, "links": 200}


def make_config(tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        phone_prefixes=["+79"],
        telegram_mtproto_ready=False,
        telegram_api_id=None,
        telegram_api_hash="",
        telegram_phone="",
        telegram_mtproto_session=tmp_path / "session",
        telegram_bot_username="",
        telegram_bot_token="",
        vk_token="",
        default_region="RU",
        suppress_file=tmp_path / "suppress.json",
        user_agent="test",
        rate_limit=0.0,
        timeout=5,
        max_retries=0,
    )


@pytest.fixture()
def service(tmp_path, monkeypatch):
    """Сервис в пустой папке: настоящие базы не трогаем."""
    for name, value in {
        "DATA_DIR": tmp_path,
        "TARGETS_FILE": tmp_path / "miniapp_targets.json",
        "EXCLUDED_FILE": tmp_path / "excluded_sources.json",
        "LAST_RUN_DB": tmp_path / "last_run.db",
        "MERGED_DB": tmp_path / "contacts.db",
        "LIVE_DB": tmp_path / "live.db",
        "TUNNEL_FILE": tmp_path / "tunnel_url.txt",
        "STATS_CACHE_FILE": tmp_path / "stats_cache.json",
        "AUTO_EXPORT_FILE": tmp_path / "auto_export.json",
    }.items():
        monkeypatch.setattr(sm, name, value)
    # Настройки автоотправки из окружения не должны просачиваться в тесты.
    for name in ("CH_AUTO_EXPORT", "CH_AUTO_EXPORT_KIND", "CH_AUTO_EXPORT_CHAT_ID"):
        monkeypatch.delenv(name, raising=False)
    return sm.Service(make_config(tmp_path), stats_worker=False)


def count_reads(service) -> dict:
    """Подменить чтение баз счётчиками — сколько раз к ним обращались."""
    calls = {"last": 0, "totals": 0}

    def fake_last() -> dict:
        calls["last"] += 1
        return dict(LAST)

    def fake_totals() -> dict:
        calls["totals"] += 1
        return dict(TOTALS)

    service._last_run_stats = fake_last  # type: ignore[method-assign]
    service._total_stats = fake_totals  # type: ignore[method-assign]
    return calls


def test_status_answers_from_snapshot_without_reading_databases(service):
    calls = count_reads(service)
    service._refresh_stats()
    assert calls == {"last": 1, "totals": 1}

    status = service.status()

    assert calls == {"last": 1, "totals": 1}, "статус не должен читать базы"
    assert status["ok"] is True
    assert status["app_version"] == sm.APP_VERSION
    assert status["contacts"] == LAST["contacts"]
    assert status["sources"] == LAST["sources"]
    assert status["totals"] == TOTALS
    assert status["last_run"]["top_chats"] == LAST["top_chats"]


def test_status_shows_progress_while_collecting(service):
    calls = count_reads(service)
    service._refresh_stats()
    with service._job_lock:
        service._job["running"] = True
        service._job["progress"] = {"contacts": 7, "sources": 2, "items": 20}

    status = service.status()

    assert status["collect"]["running"] is True
    assert status["contacts"] == 7
    assert status["items"] == 20
    assert status["last_run"]["top_chats"] == []
    assert calls == {"last": 1, "totals": 1}, "во время сбора базы не читаются"


def test_stats_are_not_refreshed_while_collecting(service):
    calls = count_reads(service)
    with service._job_lock:
        service._job["running"] = True

    service._refresh_stats()

    assert calls == {"last": 0, "totals": 0}


def test_second_collect_answers_instead_of_hanging(service):
    with service._job_lock:
        service._job["running"] = True

    answer: dict = {}
    thread = threading.Thread(target=lambda: answer.update(service.start_collect()))
    thread.start()
    thread.join(timeout=5)

    assert not thread.is_alive(), "повторный запуск не должен зависать"
    assert answer["ok"] is False
    assert "уже идёт" in answer["error"]
    assert answer["job"]["running"] is True


def test_collect_started_at_carries_utc_offset(service, monkeypatch):
    """Время прогона — с поясовым смещением.

    Раньше сервер отдавал время без пояса: браузер читал такую метку как
    местное время телефона, и таймер «Идёт парсинг (N мин)» врал на разницу
    часов между сервером и телефоном.
    """
    monkeypatch.setattr(
        service,
        "collect",
        lambda limit: {"tg": [], "vk": [], "contacts_found": 0},
    )

    answer = service.start_collect(1)
    started = answer["job"]["started_at"]

    assert started.endswith("+00:00"), f"время без пояса: {started}"
    parsed = datetime.fromisoformat(started)
    assert parsed.utcoffset() == timedelta(0)
    assert parsed.tzinfo is not None


def test_snapshot_survives_restart(service, tmp_path):
    calls = count_reads(service)
    service._refresh_stats()
    assert sm.STATS_CACHE_FILE.exists()
    saved = json.loads(sm.STATS_CACHE_FILE.read_text(encoding="utf-8"))
    assert saved["totals"] == TOTALS

    restarted = sm.Service(make_config(tmp_path), stats_worker=False)
    restarted_reads = count_reads(restarted)
    status = restarted.status()

    assert restarted_reads == {"last": 0, "totals": 0}
    assert status["contacts"] == LAST["contacts"]
    assert status["totals"] == TOTALS


def test_status_without_snapshot_answers_with_zeros(service, monkeypatch):
    monkeypatch.setattr(sm, "STATS_FIRST_WAIT_SECONDS", 0.05)
    calls = count_reads(service)

    status = service.status()

    assert calls == {"last": 0, "totals": 0}, "нет снимка — базы в запросе не читаем"
    assert status["ok"] is True
    assert status["contacts"] == 0
    assert status["totals"]["contacts"] == 0


def test_coverage_counts_found_against_subscribers():
    """Покрытие: найденные люди против счётчика подписчиков канала."""
    import sqlite3

    from contact_harvester.storage import SCHEMA

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(SCHEMA)
        conn.execute(
            """
            INSERT INTO sources (uid, platform, key, title, url, meta, created_at, updated_at)
            VALUES ('tg:bcs', 'telegram', 'bcs', 'БКС Мир инвестиций', '',
                    '{"participants_count": 1000}', '2026-01-01', '2026-01-01')
            """
        )
        conn.execute(
            """
            INSERT INTO sources (uid, platform, key, title, url, meta, created_at, updated_at)
            VALUES ('tg:chat', 'telegram', 'chat', 'Чат', '', '{}', '2026-01-01', '2026-01-01')
            """
        )
        conn.execute(
            """
            INSERT INTO contacts (kind, normalized, value, score, platform, first_seen, last_seen)
            VALUES ('phone', '+79991234567', '+79991234567', 1.0, 'telegram',
                    '2026-01-01', '2026-01-01')
            """
        )
        conn.execute(
            """
            INSERT INTO items (source_uid, fingerprint, platform, source_key, external_id,
                               kind, text, url, author, author_id, published_at, meta,
                               created_at)
            VALUES ('tg:bcs', 'fp1', 'telegram', 'bcs', 'member:1', 'member', '@a',
                    '', '', '', '', '{}', '2026-01-01')
            """
        )
        conn.execute(
            """
            INSERT INTO contact_items (contact_id, item_id, context, score, created_at)
            VALUES (1, 1, 'phone', 1.0, '2026-01-01')
            """
        )

        rows = sm.coverage_rows(conn)
    finally:
        conn.close()

    assert len(rows) == 1
    assert rows[0]["total"] == 1000
    assert rows[0]["found"] == 1
    assert rows[0]["percent"] == 0.1


# --- доставка выгрузки в Telegram ---------------------------------------

BOT_TOKEN = "123456:TEST-TOKEN"


def make_init_data(token: str = BOT_TOKEN, auth_date: int | None = None) -> str:
    """Собрать initData так же, как это делает Telegram."""
    fields = {
        "auth_date": str(auth_date if auth_date is not None else int(time.time())),
        "query_id": "AAH_test",
        "user": json.dumps({"id": 42, "first_name": "Юрий"}, separators=(",", ":")),
    }
    check = "\n".join(f"{key}={fields[key]}" for key in sorted(fields))
    secret = hmac.new(b"WebAppData", token.encode("utf-8"), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check.encode("utf-8"), hashlib.sha256).hexdigest()
    return urlencode(fields)


def test_valid_init_data_returns_user():
    user = sm.verify_init_data(make_init_data(), BOT_TOKEN)
    assert user["id"] == 42
    assert user["first_name"] == "Юрий"


def test_tampered_init_data_is_rejected():
    """Подменили id пользователя, а подпись осталась прежней."""
    with pytest.raises(ValueError):
        sm.verify_init_data(make_init_data().replace("42", "43"), BOT_TOKEN)


def test_init_data_signed_with_another_token_is_rejected():
    with pytest.raises(ValueError):
        sm.verify_init_data(make_init_data(token="999:OTHER"), BOT_TOKEN)


def test_init_data_without_hash_is_rejected():
    with pytest.raises(ValueError):
        sm.verify_init_data("auth_date=1&user=%7B%22id%22%3A42%7D", BOT_TOKEN)


def test_stale_init_data_is_rejected():
    old = int(time.time()) - sm.INIT_DATA_MAX_AGE - 60
    with pytest.raises(ValueError):
        sm.verify_init_data(make_init_data(auth_date=old), BOT_TOKEN)


def test_export_send_reports_missing_token(service):
    answer = service.send_export_to_telegram("csv", make_init_data())
    assert answer["ok"] is False
    assert "токен" in answer["error"].lower()


def test_export_send_rejects_bad_signature(service):
    service.cfg.telegram_bot_token = BOT_TOKEN
    answer = service.send_export_to_telegram("csv", make_init_data(token="999:OTHER"))
    assert answer["ok"] is False
    assert "подтвердить" in answer["error"]


# --- автоотправка выгрузки после парсинга --------------------------------

RUN_RESULT = {"tg": ["https://t.me/chatdzotti"], "vk": [], "contacts_found": 7}


def test_auto_export_sends_file_after_collect(service, monkeypatch):
    """Парсинг завершился — бот сам присылает выгрузку тому, кто её уже получал."""
    service.cfg.telegram_bot_token = BOT_TOKEN
    service._auto_export["chat_id"] = 42
    sent: list[tuple] = []
    done = threading.Event()

    def fake_send(token, chat_id, filename, payload, caption=""):
        sent.append((token, chat_id, filename, len(payload), caption))
        done.set()
        return {}

    monkeypatch.setattr(sm, "send_document", fake_send)
    monkeypatch.setattr(service, "collect", lambda limit: dict(RUN_RESULT))

    service._run_collect(1)

    assert done.wait(5), "файл должен уйти сразу после парсинга"
    token, chat_id, filename, size, caption = sent[0]
    assert (token, chat_id, filename) == (BOT_TOKEN, 42, "contacts.csv")
    assert size > 0
    assert "Парсинг завершён" in caption and "7" in caption
    assert service.job()["auto_export"]["state"] == "sending"


def test_auto_export_sends_both_formats(service, monkeypatch):
    service.cfg.telegram_bot_token = BOT_TOKEN
    service._auto_export.update({"chat_id": 42, "kind": "both"})
    sent: list[str] = []
    done = threading.Event()

    def fake_send(token, chat_id, filename, payload, caption=""):
        sent.append(filename)
        if len(sent) == 2:
            done.set()
        return {}

    monkeypatch.setattr(sm, "send_document", fake_send)
    monkeypatch.setattr(service, "collect", lambda limit: dict(RUN_RESULT))

    service._run_collect(1)

    assert done.wait(5)
    assert sorted(sent) == ["contacts.csv", "contacts.xlsx"]


def test_auto_export_skipped_without_recipient(service, monkeypatch):
    service.cfg.telegram_bot_token = BOT_TOKEN
    monkeypatch.setattr(sm, "send_document", lambda *a, **k: pytest.fail("отправлять некому"))
    monkeypatch.setattr(service, "collect", lambda limit: dict(RUN_RESULT))

    service._run_collect(1)

    auto = service.job()["auto_export"]
    assert auto["state"] == "skipped"
    assert "получатель" in auto["note"]


def test_auto_export_finds_recipient_in_bot_buffer(service, tmp_path, monkeypatch):
    """Человек нажал Start в боте — сервер сам находит его личный чат."""
    state = tmp_path / "tg_bot_state.json"
    state.write_text(
        json.dumps(
            {
                "offset": 5,
                "pending": [
                    {"update_id": 3, "message": {"chat": {"id": -1001, "type": "supergroup"}}},
                    {"update_id": 4, "message": {"chat": {"id": 77, "type": "private"}}},
                ],
            }
        ),
        encoding="utf-8",
    )
    service.cfg.telegram_bot_state = state
    service.cfg.telegram_bot_token = BOT_TOKEN
    sent: list[int] = []
    done = threading.Event()

    def fake_send(token, chat_id, filename, payload, caption=""):
        sent.append(chat_id)
        done.set()
        return {}

    monkeypatch.setattr(sm, "send_document", fake_send)
    monkeypatch.setattr(service, "collect", lambda limit: dict(RUN_RESULT))

    service._run_collect(1)

    assert done.wait(5)
    assert sent == [77], "файл уходит в личный чат, а не в группу"
    saved = json.loads(sm.AUTO_EXPORT_FILE.read_text(encoding="utf-8"))
    assert saved["chat_id"] == 77


def test_auto_export_ignores_group_chats_in_buffer(service, tmp_path, monkeypatch):
    state = tmp_path / "tg_bot_state.json"
    state.write_text(
        json.dumps(
            {"offset": 2, "pending": [{"update_id": 1, "message": {"chat": {"id": -1001, "type": "supergroup"}}}]}
        ),
        encoding="utf-8",
    )
    service.cfg.telegram_bot_state = state
    service.cfg.telegram_bot_token = BOT_TOKEN
    monkeypatch.setattr(sm, "send_document", lambda *a, **k: pytest.fail("в группу файл не шлём"))
    monkeypatch.setattr(service, "collect", lambda limit: dict(RUN_RESULT))

    service._run_collect(1)

    assert service.job()["auto_export"]["state"] == "skipped"


def test_auto_export_disabled_by_environment(service, monkeypatch):
    monkeypatch.setenv("CH_AUTO_EXPORT", "off")
    service._auto_export = service._load_auto_export()
    service.cfg.telegram_bot_token = BOT_TOKEN
    service._auto_export["chat_id"] = 42
    monkeypatch.setattr(sm, "send_document", lambda *a, **k: pytest.fail("автоотправка выключена"))
    monkeypatch.setattr(service, "collect", lambda limit: dict(RUN_RESULT))

    service._run_collect(1)

    assert service.job()["auto_export"]["state"] == "off"


def test_auto_export_skipped_when_targets_are_empty(service, monkeypatch):
    """Парсинг не запускался — слать нечего."""
    service.cfg.telegram_bot_token = BOT_TOKEN
    service._auto_export["chat_id"] = 42
    monkeypatch.setattr(sm, "send_document", lambda *a, **k: pytest.fail("парсинга не было"))
    monkeypatch.setattr(service, "collect", lambda limit: {"tg": [], "vk": [], "contacts_found": 0})

    service._run_collect(1)

    auto = service.job()["auto_export"]
    assert auto["state"] == "skipped"
    assert "целей пуст" in auto["note"]


def test_failed_collect_sends_nothing(service, monkeypatch):
    service.cfg.telegram_bot_token = BOT_TOKEN
    service._auto_export["chat_id"] = 42
    monkeypatch.setattr(sm, "send_document", lambda *a, **k: pytest.fail("сбор упал"))

    def boom(limit):
        raise RuntimeError("источник недоступен")

    monkeypatch.setattr(service, "collect", boom)

    service._run_collect(1)

    job = service.job()
    assert "недоступен" in job["error"]
    assert job["auto_export"] is None


def test_manual_export_remembers_recipient(service, monkeypatch):
    """Кнопка «Прислать в Telegram» запоминает чат для автоотправки."""
    service.cfg.telegram_bot_token = BOT_TOKEN
    monkeypatch.setattr(sm, "get_chat", lambda token, chat_id: {"id": chat_id})
    monkeypatch.setattr(sm, "send_document", lambda *a, **k: {})

    answer = service.send_export_to_telegram("xlsx", make_init_data())

    assert answer["ok"] is True
    saved = json.loads(sm.AUTO_EXPORT_FILE.read_text(encoding="utf-8"))
    assert saved["chat_id"] == 42
    assert saved["kind"] == "xlsx"
    assert service.auto_export_info() == {"enabled": True, "kind": "xlsx", "recipient": True}


def test_recipient_survives_restart(service, tmp_path, monkeypatch):
    """После перезапуска сервера автоотправка знает, кому слать файл."""
    service.cfg.telegram_bot_token = BOT_TOKEN
    monkeypatch.setattr(sm, "get_chat", lambda token, chat_id: {"id": chat_id})
    monkeypatch.setattr(sm, "send_document", lambda *a, **k: {})
    service.send_export_to_telegram("csv", make_init_data())

    restarted = sm.Service(make_config(tmp_path), stats_worker=False)

    assert restarted.auto_export_info()["recipient"] is True
    assert restarted._auto_export["chat_id"] == 42


# --- выгрузка: только последний парсинг, вкладки по видам контактов -------

def fill_db(path: Path, rows: list[tuple[str, str]]) -> None:
    """Заполнить базу контактами вида (вид, значение)."""
    from contact_harvester.storage import Storage

    storage = Storage(str(path))
    try:
        for kind, value in rows:
            storage.conn.execute(
                "INSERT INTO contacts (kind, normalized, value, display, score, name, platform, "
                "occurrences, meta, first_seen, last_seen) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    kind,
                    value,
                    value,
                    value,
                    1.0,
                    "",
                    "telegram",
                    1,
                    "{}",
                    "2026-01-01",
                    "2026-01-01",
                ),
            )
        storage.conn.commit()
    finally:
        storage.close()


def read_book(payload: bytes):
    import io

    from openpyxl import load_workbook

    return load_workbook(io.BytesIO(payload))


def test_export_takes_only_last_run(service):
    """В файл попадает последний прогон, а не вся накопленная база."""
    fill_db(sm.LAST_RUN_DB, [("phone", "+79990001122"), ("telegram", "@ivan")])
    fill_db(sm.MERGED_DB, [("phone", "+79990000000")])

    payload = service.csv_bytes().decode("utf-8-sig")

    assert "+79990001122" in payload
    assert "@ivan" in payload
    assert "+79990000000" not in payload, "старая база в выгрузку не попадает"


def test_export_keeps_website_links_in_separate_section(service):
    """Сайт — не контакт, но найти его нельзя выбрасывать: он в отдельной секции."""
    fill_db(sm.LAST_RUN_DB, [("phone", "+79990001122"), ("website", "example.com")])

    payload = service.csv_bytes().decode("utf-8-sig")

    assert "+79990001122" in payload
    assert "example.com" in payload, "найденный сайт не должен пропадать из выгрузки"
    assert "contact" in payload and "link" in payload, "раздел указан в отдельной колонке"


def test_export_sheets_are_split_by_kind(service):
    fill_db(
        sm.LAST_RUN_DB,
        [
            ("phone", "+79990001122"),
            ("telegram", "@ivan"),
            ("vk", "vk.com/ivan"),
            ("email", "ivan@example.ru"),
            ("messenger", "whatsapp:+79990001122"),
            ("website", "example.com"),
        ],
    )

    book = read_book(service.xlsx_bytes())

    assert book.sheetnames[:3] == ["Телефоны", "Telegram ID", "VK"]
    assert book.sheetnames[-1] == "Найденные места"
    assert "Email" in book.sheetnames and "Мессенджеры" in book.sheetnames

    def values(title: str) -> list[str]:
        sheet = book[title]
        return [str(row[1].value) for row in sheet.iter_rows(min_row=2)]

    assert values("Телефоны") == ["+79990001122"]
    assert values("Telegram ID") == ["@ivan"]
    assert values("VK") == ["vk.com/ivan"]
    assert values("Email") == ["ivan@example.ru"]
    assert values("Мессенджеры") == ["whatsapp:+79990001122"]
    # Сайты и видео — отдельным листом, а не в листах контактов.
    assert values("Сайты и ссылки") == ["example.com"]
    for title in ("Телефоны", "Telegram ID", "VK", "Email", "Мессенджеры"):
        assert "example.com" not in " ".join(values(title))


def test_export_puts_telegram_ids_in_own_sheet(service):
    """Контакты без публичного ника лежат в отдельном листе «Telegram по ID»."""
    fill_db(
        sm.LAST_RUN_DB,
        [("telegram", "@ivan"), ("telegram_id", "123456789"), ("phone", "+79990001122")],
    )

    book = read_book(service.xlsx_bytes())

    assert "Telegram по ID" in book.sheetnames

    def values(title: str) -> list[str]:
        sheet = book[title]
        return [str(row[1].value) for row in sheet.iter_rows(min_row=2)]

    assert values("Telegram по ID") == ["123456789"]
    assert values("Telegram ID") == ["@ivan"]


def test_export_keeps_three_main_sheets_when_empty(service):
    """Пустые вкладки «Телефоны», «Telegram ID» и «VK» всё равно есть."""
    fill_db(sm.LAST_RUN_DB, [("website", "example.com")])

    book = read_book(service.xlsx_bytes())

    assert book.sheetnames == [
        "Телефоны",
        "Telegram ID",
        "VK",
        "Сайты и ссылки",
        "Найденные места",
    ]
    assert book["Телефоны"].max_row == 1, "только строка заголовков"


def test_export_without_run_is_empty(service):
    payload = service.csv_bytes().decode("utf-8-sig")

    assert payload.strip() == ",".join(list(sm.CONTACT_FIELDS) + ["section"])


def test_export_puts_youtube_links_into_links_sheet(service):
    """Видео с YouTube — отдельным листом, но из выгрузки не пропадает."""
    fill_db(
        sm.LAST_RUN_DB,
        [
            ("phone", "+79990001122"),
            ("messenger", "https://youtu.be/jzQ3lBZiJ_Y"),
            ("messenger", "https://www.youtube.com/live/Xof2p-nbavg"),
            ("messenger", "whatsapp:+79990001122"),
        ],
    )

    payload = service.csv_bytes().decode("utf-8-sig")

    assert "+79990001122" in payload
    assert "whatsapp:+79990001122" in payload
    assert "youtu.be" in payload
    assert "youtube.com" in payload

    book = read_book(service.xlsx_bytes())
    assert book["Мессенджеры"].max_row == 2, "в листе мессенджеров остался только мессенджер"

    def values(title: str) -> list[str]:
        sheet = book[title]
        return [str(row[1].value) for row in sheet.iter_rows(min_row=2)]

    assert len(values("Сайты и ссылки")) == 2, "оба видео — в листе ссылок"


def test_status_reports_export_counts(service):
    """Подсказка на телефоне показывает цифры файла, а не всей базы."""
    fill_db(
        sm.LAST_RUN_DB,
        [
            ("phone", "+79990001122"),
            ("website", "example.com"),
            ("messenger", "https://youtu.be/jzQ3lBZiJ_Y"),
        ],
    )

    service._refresh_stats()
    status = service.status()

    assert status["export"]["contacts"] == 3
    assert status["export"]["links"] == 2
    assert status["export"]["sources"] == 0
    assert status["totals"]["contacts"] == 0, "накопленная база в подсказку не идёт"


# --- выгрузка: боты и городские телефоны в выборку не попадают ------------


def test_export_drops_bot_contacts(service):
    """Боты (имя пользователя на «bot») — служебные, в выборку не идут."""
    fill_db(
        sm.LAST_RUN_DB,
        [
            ("telegram", "ivan_petroff"),
            ("telegram", "helper_bot"),
            ("messenger", "sales_manager_bot"),
        ],
    )

    payload = service.csv_bytes().decode("utf-8-sig")

    assert "ivan_petroff" in payload
    assert "helper_bot" not in payload
    assert "sales_manager_bot" not in payload


def test_export_drops_city_and_free_phones(service):
    """Городские и бесплатные номера не нужны — остаются только мобильные."""
    fill_db(
        sm.LAST_RUN_DB,
        [
            ("phone", "+79161234567"),
            ("phone", "+74951234567"),
            ("phone", "+78001234567"),
        ],
    )

    payload = service.csv_bytes().decode("utf-8-sig")

    assert "+79161234567" in payload
    assert "+74951234567" not in payload
    assert "+78001234567" not in payload


# --- неудачный прогон не стирает прошлый результат и не шлёт пустой файл --


def test_empty_run_keeps_previous_results(service, monkeypatch):
    """Все цели недоступны — прошлый прогон и выгрузка остаются на месте."""
    monkeypatch.setattr(sm, "STATS_FIRST_WAIT_SECONDS", 0.05)
    fill_db(sm.LAST_RUN_DB, [("phone", "+79990001122")])
    service.set_targets(["https://t.me/+invite"], [])

    class FailingSource:
        platform = "telegram"

        def should_skip(self, target):
            return False

        def resolve(self, target):
            raise ValueError("приглашение недоступно")

    monkeypatch.setattr(service, "_telegram_source", lambda: FailingSource())

    result = service.collect(10)

    assert result["errors"], "причина ошибки должна попадать в результат"
    assert result.get("kept_previous") is True
    payload = service.csv_bytes().decode("utf-8-sig")
    assert "+79990001122" in payload, "прежний прогон остался в выгрузке"
    assert not sm.LAST_RUN_DB.with_name("last_run.prev.db").exists(), "временная копия убрана"


def test_auto_export_skipped_when_nothing_collected(service, monkeypatch):
    """Прогон ничего не нашёл — пустой файл в Telegram не уходит."""
    service.cfg.telegram_bot_token = BOT_TOKEN
    service._auto_export["chat_id"] = 42
    monkeypatch.setattr(sm, "send_document", lambda *a, **k: pytest.fail("пустой файл не шлём"))
    monkeypatch.setattr(
        service,
        "collect",
        lambda limit: {
            "tg": ["https://t.me/+invite"],
            "vk": [],
            "contacts_found": 0,
            "items_seen": 0,
        },
    )

    service._run_collect(1)

    auto = service.job()["auto_export"]
    assert auto["state"] == "skipped"
    assert "ничего не собрал" in auto["note"]


def test_auto_export_sent_when_export_has_only_links(service, monkeypatch):
    """В прогоне нашлись только сайты — файл всё равно отправляем: это результат."""
    fill_db(sm.LAST_RUN_DB, [("website", "example.com")])
    service.cfg.telegram_bot_token = BOT_TOKEN
    # Формат задаём явно: иначе тест зависит от настроек автоотправки на диске.
    service._auto_export.update({"chat_id": 42, "kind": "csv"})
    sent: list[str] = []
    done = threading.Event()

    def fake_send(token, chat_id, filename, payload, caption=""):
        sent.append(filename)
        done.set()

    monkeypatch.setattr(sm, "send_document", fake_send)
    monkeypatch.setattr(
        service,
        "collect",
        lambda limit: {
            "tg": ["https://t.me/chat"],
            "vk": [],
            "contacts_found": 3,
            "items_seen": 40,
        },
    )

    service._run_collect(1)

    assert done.wait(5), "файл с найденными ссылками должен уйти"
    assert sent == ["contacts.csv"]
    assert service.job()["auto_export"]["state"] == "sending"


def test_auto_export_skipped_when_export_is_empty(service, monkeypatch):
    """В базе прогона ничего нет — пустой файл не шлём."""
    fill_db(sm.LAST_RUN_DB, [])
    service.cfg.telegram_bot_token = BOT_TOKEN
    service._auto_export["chat_id"] = 42
    monkeypatch.setattr(sm, "send_document", lambda *a, **k: pytest.fail("в выгрузке пусто"))
    monkeypatch.setattr(
        service,
        "collect",
        lambda limit: {
            "tg": ["https://t.me/chat"],
            "vk": [],
            "contacts_found": 3,
            "items_seen": 40,
        },
    )

    service._run_collect(1)

    auto = service.job()["auto_export"]
    assert auto["state"] == "skipped"
    assert "нет контактов" in auto["note"]
