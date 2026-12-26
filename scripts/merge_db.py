"""Слияние нескольких баз контактов в одну (VK + Telegram и т. п.).

Копирует источники, элементы, контакты и связи «контакт ↔ место находки»
с сохранением дедупликации: одинаковые контакты объединяются, у них
суммируются вхождения и расширяется диапазон дат.

Пример:
    python scripts/merge_db.py --out ./data/contacts.db ./data/vk.db ./data/tg.db
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path


def _rows(conn: sqlite3.Connection, sql: str) -> list[sqlite3.Row]:
    conn.row_factory = sqlite3.Row
    return list(conn.execute(sql))


def target_slugs(target: str) -> set[str]:
    """Варианты имени источника для цели: @name, t.me/name, https://vk.com/name.

    По этим вариантам источник опознаётся в базе, где ключом может быть
    и @username, и числовой id канала.
    """
    raw = str(target or "").strip().lower()
    if not raw:
        return set()
    raw = raw.split("?", 1)[0].split("#", 1)[0]
    slugs = {raw, raw.lstrip("@"), raw.rstrip("/")}
    tail = raw.rstrip("/").rsplit("/", 1)[-1].lstrip("@")
    if tail:
        slugs.add(tail)
    return {slug for slug in slugs if slug}


def source_slugs(key: str, url: str) -> set[str]:
    """Варианты имени источника из базы: ключ и хвост адреса."""
    slugs = target_slugs(key)
    tail = str(url or "").strip().rstrip("/").rsplit("/", 1)[-1].lower()
    if tail:
        slugs.add(tail)
    return {slug for slug in slugs if slug}


def matches_target(key: str, url: str, target: str) -> bool:
    """Совпадает ли источник в базе с указанной целью."""
    wanted = target_slugs(target)
    if not wanted:
        return False
    return bool(wanted & source_slugs(key, url))


def merge(
    target_path: Path,
    source_paths: list[Path],
    exclude: dict[str, set[str]] | None = None,
) -> tuple[int, int, int, int]:
    """Возвращает (источники, элементы, контакты, связи).

    exclude — словарь {платформа: набор имён источников}, которые не попадают
    в итоговую базу (пользователь удалил их в Mini App).
    """
    excluded_slugs = {
        platform: {slug for slug in slugs if slug} for platform, slugs in (exclude or {}).items()
    }
    target_path.parent.mkdir(parents=True, exist_ok=True)
    target = sqlite3.connect(str(target_path))
    target.row_factory = sqlite3.Row
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
    from contact_harvester.storage import SCHEMA

    target.executescript(SCHEMA)
    target.commit()

    counts = {"sources": 0, "items": 0, "contacts": 0, "links": 0}

    for source_path in source_paths:
        if not source_path.exists():
            print(f"Пропущено (нет файла): {source_path}")
            continue

        source = sqlite3.connect(str(source_path))
        source.row_factory = sqlite3.Row

        # --- источники: пропускаем те, что пользователь удалил в Mini App ---
        source_rows = _rows(source, "SELECT * FROM sources")
        skip_uids: set[str] = set()
        for row in source_rows:
            slugs = excluded_slugs.get(str(row["platform"] or "")) or set()
            if slugs and (slugs & source_slugs(row["key"], row["url"])):
                skip_uids.add(str(row["uid"]))
                print(f"  исключён источник: {row['platform']}:{row['key']}")

        # --- источники ---
        for row in source_rows:
            if row["uid"] in skip_uids:
                continue
            exists = target.execute(
                "SELECT 1 FROM sources WHERE uid = ?", (row["uid"],)
            ).fetchone()
            # Название и meta обновляем, если в новой базе они богаче: иначе
            # в итоговой базе остаётся пустое описание источника и по нему
            # нельзя понять, сколько подписчиков нашлось.
            target.execute(
                """
                INSERT INTO sources
                    (uid, platform, key, title, url, meta, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(uid) DO UPDATE SET
                    title = COALESCE(NULLIF(excluded.title, ''), sources.title),
                    url = COALESCE(NULLIF(excluded.url, ''), sources.url),
                    meta = CASE
                        WHEN length(COALESCE(excluded.meta, ''))
                             > length(COALESCE(sources.meta, ''))
                        THEN excluded.meta ELSE sources.meta END,
                    updated_at = excluded.updated_at
                """,
                (
                    row["uid"], row["platform"], row["key"], row["title"],
                    row["url"], row["meta"], row["created_at"], row["updated_at"],
                ),
            )
            if not exists:
                counts["sources"] += 1

        # --- элементы ---
        for row in _rows(source, "SELECT * FROM items"):
            if row["source_uid"] in skip_uids:
                continue
            before = target.total_changes
            target.execute(
                """
                INSERT OR IGNORE INTO items
                    (source_uid, fingerprint, platform, source_key, external_id,
                     kind, text, url, author, author_id, published_at, meta, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["source_uid"], row["fingerprint"], row["platform"],
                    row["source_key"], row["external_id"], row["kind"], row["text"],
                    row["url"], row["author"], row["author_id"], row["published_at"],
                    row["meta"], row["created_at"],
                ),
            )
            if target.total_changes > before:
                counts["items"] += 1

        # --- контакты ---
        for row in _rows(source, "SELECT * FROM contacts"):
            existing = target.execute(
                "SELECT id, occurrences, first_seen, last_seen, score, display, name, "
                "tg_username, tg_user_id, company, website "
                "FROM contacts WHERE kind = ? AND normalized = ?",
                (row["kind"], row["normalized"]),
            ).fetchone()
            if existing:
                target.execute(
                    """
                    UPDATE contacts
                       SET occurrences = ?, first_seen = ?, last_seen = ?,
                           score = ?, display = ?, name = ?,
                           tg_username = CASE WHEN contacts.tg_username = '' THEN ? ELSE contacts.tg_username END,
                           tg_user_id  = CASE WHEN contacts.tg_user_id  = '' THEN ? ELSE contacts.tg_user_id  END,
                           company     = CASE WHEN contacts.company     = '' THEN ? ELSE contacts.company     END,
                           website     = CASE WHEN contacts.website     = '' THEN ? ELSE contacts.website     END
                     WHERE id = ?
                    """,
                    (
                        (existing["occurrences"] or 0) + (row["occurrences"] or 0),
                        min(existing["first_seen"] or "", row["first_seen"] or ""),
                        max(existing["last_seen"] or "", row["last_seen"] or ""),
                        max(existing["score"] or 0, row["score"] or 0),
                        existing["display"] or row["display"],
                        existing["name"] or row["name"],
                        row["tg_username"] or "",
                        row["tg_user_id"] or "",
                        row["company"] or "",
                        row["website"] or "",
                        existing["id"],
                    ),
                )
                continue

            before = target.total_changes
            target.execute(
                """
                INSERT OR IGNORE INTO contacts
                    (kind, normalized, value, display, score, name, platform,
                     occurrences, meta, first_seen, last_seen,
                     tg_username, tg_user_id, company, website)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["kind"], row["normalized"], row["value"], row["display"],
                    row["score"], row["name"], row["platform"], row["occurrences"],
                    row["meta"], row["first_seen"], row["last_seen"],
                    row["tg_username"] or "", row["tg_user_id"] or "",
                    row["company"] or "", row["website"] or "",
                ),
            )
            if target.total_changes > before:
                counts["contacts"] += 1

        # --- связи ---
        # id в разных базах не совпадают, поэтому связываем по естественным
        # ключам: (kind, normalized) у контакта и fingerprint у элемента.
        for row in _rows(
            source,
            """
            SELECT c.kind, c.normalized, i.fingerprint,
                   ci.context, ci.score, ci.created_at
              FROM contact_items ci
              JOIN contacts c ON c.id = ci.contact_id
              JOIN items   i ON i.id = ci.item_id
            """,
        ):
            contact = target.execute(
                "SELECT id FROM contacts WHERE kind = ? AND normalized = ?",
                (row["kind"], row["normalized"]),
            ).fetchone()
            if contact is None:
                continue
            item = target.execute(
                "SELECT id FROM items WHERE fingerprint = ?", (row["fingerprint"],)
            ).fetchone()
            if item is None:
                continue
            before = target.total_changes
            target.execute(
                """
                INSERT OR IGNORE INTO contact_items
                    (contact_id, item_id, context, score, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    contact["id"], item["id"], row["context"], row["score"],
                    row["created_at"],
                ),
            )
            if target.total_changes > before:
                counts["links"] += 1

        source.close()
        target.commit()
        print(f"Слито: {source_path.name}")

    # Контакты без связей (все их находки — в удалённых источниках) не нужны.
    cursor = target.execute(
        "DELETE FROM contacts WHERE id NOT IN (SELECT contact_id FROM contact_items)"
    )
    if cursor.rowcount and cursor.rowcount > 0:
        counts["contacts"] = max(0, counts["contacts"] - cursor.rowcount)
        print(f"  убрано контактов без источников: {cursor.rowcount}")

    target.commit()
    target.close()
    return (
        counts["sources"],
        counts["items"],
        counts["contacts"],
        counts["links"],
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Слияние баз контактов")
    parser.add_argument("--out", required=True, help="путь итоговой базы")
    parser.add_argument(
        "--exclude",
        help="JSON-файл со списком удалённых источников: {\"tg\": [...], \"vk\": [...]}",
    )
    parser.add_argument("dbs", nargs="+", help="базы-источники")
    args = parser.parse_args()

    sources = [Path(item) for item in args.dbs]
    out = Path(args.out)
    if out.exists():
        out.unlink()

    exclude: dict[str, set[str]] = {}
    if args.exclude:
        import json

        try:
            data = json.loads(Path(args.exclude).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        for platform in ("tg", "vk"):
            values = data.get(platform) or []
            if isinstance(values, list):
                exclude[platform] = {str(item) for item in values}

    counts = merge(out, sources, exclude=exclude or None)
    print(
        f"Готово: источников {counts[0]}, элементов {counts[1]}, "
        f"контактов {counts[2]}, связей {counts[3]} -> {out}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
