"""Переиндексация контактов в готовой базе: повторный разбор уже собранных сообщений.

Нужна, когда правила извлечения изменились: сообщения заново не читаются, а контакты
пересчитываются по тексту, который уже лежит в базе. Заодно подтягиваются данные
автора (Telegram-ник и id), компания и сайт — из метаданных элемента и источника.

Пример:
    python scripts/reindex.py ./data/tg.db
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from contact_harvester.config import load_config, load_dotenv  # noqa: E402
from contact_harvester.engine import extract_contacts  # noqa: E402
from contact_harvester.models import RawItem, Source  # noqa: E402
from contact_harvester.pipeline import (  # noqa: E402
    enrich_contact,
    is_suppressed,
    load_suppressions,
)
from contact_harvester.storage import Storage  # noqa: E402


def _as_dict(raw: str | None) -> dict:
    try:
        data = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def main() -> int:
    if len(sys.argv) < 2:
        print("Укажите базу: python scripts/reindex.py data/tg.db")
        return 1

    load_dotenv(ROOT / ".env")
    cfg = load_config()
    db_path = Path(sys.argv[1])
    if not db_path.exists():
        print(f"База не найдена: {db_path}")
        return 1

    # Порог берём тот же, что и при сборе: по умолчанию 0 (сайты и ники тоже важны).
    min_score = 0.0
    if "--min-score" in sys.argv:
        index = sys.argv.index("--min-score")
        if index + 1 < len(sys.argv):
            min_score = float(sys.argv[index + 1])

    suppressions = load_suppressions(cfg.suppress_file)

    storage = Storage(str(db_path))
    try:
        items = storage.conn.execute(
            "SELECT id, text, platform, kind, meta, author, author_id, source_uid FROM items"
        ).fetchall()
        print(f"Элементов к переиндексации: {len(items)}")

        sources = {
            row["uid"]: row
            for row in storage.conn.execute(
                "SELECT uid, platform, key, title, url, meta FROM sources"
            )
        }

        # Чистим связи и контакты: старые правила могли дать ложные срабатывания.
        storage.conn.execute("DELETE FROM contact_items")
        storage.conn.execute("DELETE FROM contacts")
        storage.conn.commit()

        contacts_count = 0
        links = 0
        with_username = 0
        with_company = 0
        with_website = 0
        for index, row in enumerate(items, start=1):
            item_meta = _as_dict(row["meta"])
            found = extract_contacts(
                row["text"],
                platform=row["platform"],
                source_kind=row["kind"],
                default_region=cfg.default_region,
                phone_prefixes=cfg.phone_prefixes or None,
            )
            if not found:
                continue
            source_row = sources.get(row["source_uid"])
            source = Source(
                platform=row["platform"],
                key=source_row["key"] if source_row else row["source_uid"],
                title=source_row["title"] if source_row else "",
                url=source_row["url"] if source_row else "",
                meta=_as_dict(source_row["meta"] if source_row else None),
            )
            item = RawItem(
                platform=row["platform"],
                source_key=source.key,
                external_id=str(row["id"]),
                text=row["text"],
                kind=row["kind"],
                author=row["author"] or "",
                author_id=row["author_id"] or "",
                meta=item_meta,
            )
            for contact in found:
                if contact.score < min_score:
                    continue
                if is_suppressed(contact.normalized, suppressions) or is_suppressed(
                    contact.value, suppressions
                ):
                    continue
                enrich_contact(contact, item, source)
                if contact.meta.get("tg_username"):
                    with_username += 1
                if contact.meta.get("company"):
                    with_company += 1
                if contact.meta.get("website"):
                    with_website += 1
                contact_id = storage.upsert_contact(contact)
                contacts_count += 1
                if storage.link_contact(contact_id, int(row["id"]), contact.context, contact.score):
                    links += 1
            if index % 5000 == 0:
                storage.commit()
                print(f"  обработано {index}/{len(items)}")

        storage.commit()

        total_contacts = storage.conn.execute("SELECT COUNT(*) FROM contacts").fetchone()[0]
        total_links = storage.conn.execute("SELECT COUNT(*) FROM contact_items").fetchone()[0]
        print(
            f"Готово: контактов {total_contacts} (найдено {contacts_count}), "
            f"связей {total_links} (новых {links})"
        )
        print(
            f"С ником: {with_username}, с компанией: {with_company}, с сайтом: {with_website}"
        )
    finally:
        storage.close()

    return 0


if __name__ == "__main__":
    sys.exit(main())
