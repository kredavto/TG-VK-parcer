"""Хранилище SQLite: источники, элементы, контакты и связи."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Iterable

from .models import Contact, Hit, RawItem, Source, utcnow

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS sources (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    uid          TEXT UNIQUE NOT NULL,
    platform     TEXT NOT NULL,
    key          TEXT NOT NULL,
    title        TEXT DEFAULT '',
    url          TEXT DEFAULT '',
    meta         TEXT DEFAULT '{}',
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS items (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    source_uid   TEXT NOT NULL,
    fingerprint  TEXT UNIQUE NOT NULL,
    platform     TEXT NOT NULL,
    source_key   TEXT NOT NULL,
    external_id  TEXT NOT NULL,
    kind         TEXT NOT NULL,
    text         TEXT NOT NULL,
    url          TEXT DEFAULT '',
    author       TEXT DEFAULT '',
    author_id    TEXT DEFAULT '',
    published_at TEXT DEFAULT '',
    meta         TEXT DEFAULT '{}',
    created_at   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_items_source ON items(source_uid);
CREATE INDEX IF NOT EXISTS idx_items_kind ON items(kind);

CREATE TABLE IF NOT EXISTS contacts (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    kind         TEXT NOT NULL,
    normalized   TEXT NOT NULL,
    value        TEXT NOT NULL,
    display      TEXT DEFAULT '',
    score        REAL DEFAULT 0,
    name         TEXT DEFAULT '',
    platform     TEXT DEFAULT '',
    occurrences  INTEGER DEFAULT 0,
    meta         TEXT DEFAULT '{}',
    tg_username  TEXT DEFAULT '',
    tg_user_id   TEXT DEFAULT '',
    company      TEXT DEFAULT '',
    website      TEXT DEFAULT '',
    first_seen   TEXT NOT NULL,
    last_seen    TEXT NOT NULL,
    UNIQUE (kind, normalized)
);

CREATE INDEX IF NOT EXISTS idx_contacts_kind ON contacts(kind);
CREATE INDEX IF NOT EXISTS idx_contacts_score ON contacts(score DESC);

CREATE TABLE IF NOT EXISTS contact_items (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    contact_id   INTEGER NOT NULL REFERENCES contacts(id) ON DELETE CASCADE,
    item_id      INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    context      TEXT DEFAULT '',
    score        REAL DEFAULT 0,
    created_at   TEXT NOT NULL,
    UNIQUE (contact_id, item_id)
);

CREATE INDEX IF NOT EXISTS idx_contact_items_contact ON contact_items(contact_id);
"""

#: Дополнительные колонки карточки контакта (добавляются миграцией).
CONTACT_EXTRA_COLUMNS = {
    "tg_username": "TEXT DEFAULT ''",
    "tg_user_id": "TEXT DEFAULT ''",
    "company": "TEXT DEFAULT ''",
    "website": "TEXT DEFAULT ''",
}


class Storage:
    """Обёртка над SQLite-базой контактов."""

    def __init__(self, db_path: str | Path) -> None:
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self._migrate()
        self.conn.commit()

    def _migrate(self) -> None:
        """Добавляет новые колонки в базы, созданные до их появления."""
        existing = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(contacts)").fetchall()
        }
        for column, definition in CONTACT_EXTRA_COLUMNS.items():
            if column not in existing:
                self.conn.execute(f"ALTER TABLE contacts ADD COLUMN {column} {definition}")

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "Storage":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # --- Источники --------------------------------------------------------
    def upsert_source(self, source: Source) -> int:
        now = utcnow()
        row = self.conn.execute(
            "SELECT id FROM sources WHERE uid = ?", (source.uid,)
        ).fetchone()
        if row:
            self.conn.execute(
                "UPDATE sources SET title=?, url=?, meta=?, updated_at=? WHERE id=?",
                (
                    source.title,
                    source.url,
                    json.dumps(source.meta, ensure_ascii=False),
                    now,
                    row["id"],
                ),
            )
            return int(row["id"])
        cursor = self.conn.execute(
            "INSERT INTO sources (uid, platform, key, title, url, meta, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (
                source.uid,
                source.platform,
                source.key,
                source.title,
                source.url,
                json.dumps(source.meta, ensure_ascii=False),
                now,
                now,
            ),
        )
        return int(cursor.lastrowid)

    # --- Элементы ---------------------------------------------------------
    def item_exists(self, fingerprint: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM items WHERE fingerprint = ? LIMIT 1", (fingerprint,)
        ).fetchone()
        return row is not None

    def add_item(self, item: RawItem, source_uid: str) -> int:
        cursor = self.conn.execute(
            "INSERT OR IGNORE INTO items "
            "(source_uid, fingerprint, platform, source_key, external_id, kind, text, url, "
            " author, author_id, published_at, meta, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                source_uid,
                item.fingerprint,
                item.platform,
                item.source_key,
                item.external_id,
                item.kind,
                item.text,
                item.url,
                item.author,
                item.author_id,
                item.published_at,
                json.dumps(item.meta, ensure_ascii=False),
                utcnow(),
            ),
        )
        if cursor.rowcount:
            # Строка вставлена — возвращаем её id.
            return int(cursor.lastrowid)
        row = self.conn.execute(
            "SELECT id, meta, author, author_id FROM items WHERE fingerprint = ?",
            (item.fingerprint,),
        ).fetchone()
        if row:
            # Элемент уже был: дополняем метаданные (ник автора, компания, сайт).
            try:
                stored = json.loads(row["meta"] or "{}")
            except (TypeError, ValueError):
                stored = {}
            if not isinstance(stored, dict):
                stored = {}
            merged = {
                **stored,
                **{key: value for key, value in item.meta.items() if value not in (None, "")},
            }
            self.conn.execute(
                "UPDATE items SET meta=?, author=CASE WHEN author='' THEN ? ELSE author END, "
                "author_id=CASE WHEN author_id='' THEN ? ELSE author_id END WHERE id=?",
                (
                    json.dumps(merged, ensure_ascii=False),
                    item.author,
                    item.author_id,
                    row["id"],
                ),
            )
            return int(row["id"])
        return 0

    # --- Контакты ---------------------------------------------------------
    def upsert_contact(self, contact: Contact) -> int:
        now = utcnow()
        extra = {
            key: str(contact.meta.get(key) or "") for key in CONTACT_EXTRA_COLUMNS
        }
        row = self.conn.execute(
            "SELECT id, score, occurrences, meta FROM contacts WHERE kind = ? AND normalized = ?",
            (contact.kind, contact.normalized),
        ).fetchone()

        if row:
            # Сохраняем максимальную оценку и последнее появление
            new_score = max(float(row["score"]), float(contact.score))
            try:
                stored_meta = json.loads(row["meta"] or "{}")
            except (TypeError, ValueError):
                stored_meta = {}
            if not isinstance(stored_meta, dict):
                stored_meta = {}
            merged_meta = {
                **stored_meta,
                **{key: value for key, value in contact.meta.items() if value not in (None, "")},
            }
            self.conn.execute(
                "UPDATE contacts SET display=?, score=?, name=CASE WHEN name='' THEN ? ELSE name END, "
                "last_seen=?, meta=?, "
                "tg_username=CASE WHEN tg_username='' THEN ? ELSE tg_username END, "
                "tg_user_id=CASE WHEN tg_user_id='' THEN ? ELSE tg_user_id END, "
                "company=CASE WHEN company='' THEN ? ELSE company END, "
                "website=CASE WHEN website='' THEN ? ELSE website END "
                "WHERE id=?",
                (
                    contact.display or contact.value,
                    new_score,
                    contact.name,
                    now,
                    json.dumps(merged_meta, ensure_ascii=False),
                    extra["tg_username"],
                    extra["tg_user_id"],
                    extra["company"],
                    extra["website"],
                    row["id"],
                ),
            )
            return int(row["id"])

        cursor = self.conn.execute(
            "INSERT INTO contacts (kind, normalized, value, display, score, name, platform, "
            "occurrences, meta, first_seen, last_seen, tg_username, tg_user_id, company, website) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                contact.kind,
                contact.normalized,
                contact.value,
                contact.display or contact.value,
                contact.score,
                contact.name,
                contact.platform,
                0,
                json.dumps(contact.meta, ensure_ascii=False),
                now,
                now,
                extra["tg_username"],
                extra["tg_user_id"],
                extra["company"],
                extra["website"],
            ),
        )
        return int(cursor.lastrowid)

    def link_contact(self, contact_id: int, item_id: int, context: str, score: float) -> bool:
        """Связывает контакт с элементом. Возвращает True, если связь новая."""
        cursor = self.conn.execute(
            "INSERT OR IGNORE INTO contact_items (contact_id, item_id, context, score, created_at) "
            "VALUES (?,?,?,?,?)",
            (contact_id, item_id, context, score, utcnow()),
        )
        if cursor.rowcount:
            self.conn.execute(
                "UPDATE contacts SET occurrences = occurrences + 1 WHERE id = ?", (contact_id,)
            )
            return True
        return False

    def save_hits(self, hits: Iterable[Hit], source_uid: str) -> tuple[int, int]:
        """Сохраняет связи контакт↔элемент. Возвращает (контактов, новых_связей)."""
        contacts_count = 0
        links = 0
        for hit in hits:
            contact_id = self.upsert_contact(hit.contact)
            item_id = self.add_item(hit.item, source_uid)
            if item_id:
                if self.link_contact(contact_id, item_id, hit.contact.context, hit.contact.score):
                    links += 1
                contacts_count += 1
        self.conn.commit()
        return contacts_count, links

    def commit(self) -> None:
        """Фиксирует текущие изменения."""
        self.conn.commit()

    # --- Чтение -----------------------------------------------------------
    def list_contacts(
        self,
        *,
        kinds: list[str] | None = None,
        min_score: float = 0.0,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        clauses = ["score >= ?"]
        params: list[Any] = [min_score]
        if kinds:
            placeholders = ",".join("?" for _ in kinds)
            clauses.append(f"kind IN ({placeholders})")
            params.extend(kinds)
        query = (
            "SELECT id, kind, normalized, value, display, score, name, platform, occurrences, "
            "first_seen, last_seen, meta, "
            "tg_username, tg_user_id, company, website, "
            "(SELECT COUNT(DISTINCT i.source_uid) FROM contact_items ci "
            "  JOIN items i ON i.id = ci.item_id WHERE ci.contact_id = contacts.id) "
            "  AS source_count, "
            "(SELECT GROUP_CONCAT(t.title, ', ') FROM ("
            "   SELECT DISTINCT COALESCE(NULLIF(s.title, ''), s.key) AS title "
            "     FROM contact_items ci "
            "     JOIN items i ON i.id = ci.item_id "
            "     JOIN sources s ON s.uid = i.source_uid "
            "    WHERE ci.contact_id = contacts.id) AS t) "
            "  AS source_titles, "
            "(SELECT GROUP_CONCAT(t.origin, ', ') FROM ("
            "   SELECT DISTINCT CASE WHEN json_valid(i.meta) "
            "     THEN json_extract(i.meta, '$.origin_chat') END AS origin "
            "     FROM contact_items ci "
            "     JOIN items i ON i.id = ci.item_id "
            "    WHERE ci.contact_id = contacts.id) AS t) "
            "  AS origin_chats "
            "FROM contacts WHERE "
            + " AND ".join(clauses)
            + " ORDER BY score DESC, occurrences DESC, kind"
        )
        if limit:
            query += f" LIMIT {int(limit)}"
        rows = self.conn.execute(query, params).fetchall()
        return [dict(row) for row in rows]

    def list_hits(
        self,
        *,
        kinds: list[str] | None = None,
        min_score: float = 0.0,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        clauses = ["c.score >= ?"]
        params: list[Any] = [min_score]
        if kinds:
            placeholders = ",".join("?" for _ in kinds)
            clauses.append(f"c.kind IN ({placeholders})")
            params.extend(kinds)
        query = (
            "SELECT c.kind, c.normalized, c.value, c.display, c.score, c.name, c.platform, "
            "c.occurrences, i.kind AS item_kind, i.text, i.url AS item_url, i.author, "
            "i.published_at, i.external_id, s.platform AS source_platform, "
            "s.key AS source_key, s.title AS source_title, s.url AS source_url, ci.context "
            "FROM contact_items ci "
            "JOIN contacts c ON c.id = ci.contact_id "
            "JOIN items i ON i.id = ci.item_id "
            "JOIN sources s ON s.uid = i.source_uid "
            "WHERE " + " AND ".join(clauses) +
            " ORDER BY c.score DESC, c.kind"
        )
        if limit:
            query += f" LIMIT {int(limit)}"
        rows = self.conn.execute(query, params).fetchall()
        return [dict(row) for row in rows]

    def stats(self) -> dict[str, Any]:
        total_contacts = self.conn.execute("SELECT COUNT(*) FROM contacts").fetchone()[0]
        total_items = self.conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        total_links = self.conn.execute("SELECT COUNT(*) FROM contact_items").fetchone()[0]
        by_kind = {
            row["kind"]: row["cnt"]
            for row in self.conn.execute(
                "SELECT kind, COUNT(*) AS cnt FROM contacts GROUP BY kind ORDER BY cnt DESC"
            )
        }
        by_source = {
            f"{row['platform']}:{row['key']}": row["cnt"]
            for row in self.conn.execute(
                "SELECT s.platform, s.key, COUNT(DISTINCT c.id) AS cnt "
                "FROM contact_items ci "
                "JOIN contacts c ON c.id = ci.contact_id "
                "JOIN items i ON i.id = ci.item_id "
                "JOIN sources s ON s.uid = i.source_uid "
                "GROUP BY s.platform, s.key ORDER BY cnt DESC"
            )
        }
        return {
            "contacts": total_contacts,
            "items": total_items,
            "links": total_links,
            "by_kind": by_kind,
            "by_source": by_source,
        }
