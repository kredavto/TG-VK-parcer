"""Собрать данные для Telegram Mini App из базы контактов.

Готовит статический снапшот: сводка, разбивка по типам, топ чатов и список
источников. Сами контакты в снапшот намеренно не попадают — дашборд показывает
только статистику, а контакты выгружаются CSV-файлом (scripts/serve_miniapp.py).

Снапшот шифруется AES-256-GCM ключом из ссылки (параметр ?key=...), поэтому
без ключа данные не расшифровываются даже при прямой загрузке файла.

Пример:
    python scripts/build_miniapp.py --db ./data/contacts.db --out ./miniapp
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import secrets
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

PBKDF2_ITERATIONS = 150_000


def derive_key(passphrase: str, salt: bytes) -> bytes:
    """PBKDF2-HMAC-SHA256 -> 32 байта для AES-256-GCM."""
    return hashlib.pbkdf2_hmac("sha256", passphrase.encode("utf-8"), salt, PBKDF2_ITERATIONS, dklen=32)


def encrypt(payload: bytes, passphrase: str) -> dict:
    """AES-256-GCM. Возвращает контейнер {salt, iv, data} в base64."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    salt = os.urandom(16)
    iv = os.urandom(12)
    cipher = AESGCM(derive_key(passphrase, salt))
    data = cipher.encrypt(iv, payload, None)
    return {
        "alg": "AES-256-GCM",
        "kdf": "PBKDF2-SHA256",
        "iterations": PBKDF2_ITERATIONS,
        "salt": base64.b64encode(salt).decode("ascii"),
        "iv": base64.b64encode(iv).decode("ascii"),
        "data": base64.b64encode(data).decode("ascii"),
    }


def collector_hosts() -> list[str]:
    """Адреса сервера сбора, которые приложение перебирает при подключении.

    Первым идёт публичный https-туннель (если он запущен) — он работает
    с телефона из любой сети и не блокируется как смешанное содержимое.
    Дальше — адреса в локальной сети и 127.0.0.1 для компьютера.
    """
    port = os.environ.get("CH_MINIAPP_PORT", "8899")
    hosts: list[str] = []
    tunnel_file = ROOT / "data" / "tunnel_url.txt"
    if tunnel_file.exists():
        tunnel = tunnel_file.read_text(encoding="utf-8").strip()
        if tunnel.startswith("https://"):
            hosts.append(tunnel)
    try:
        sys.path.insert(0, str(ROOT / "scripts"))
        from serve_miniapp import lan_ips  # noqa: PLC0415

        addresses = lan_ips()
    except Exception:  # noqa: BLE001 - снимок собираем даже без списка адресов
        addresses = []
    hosts.extend(f"http://{address}:{port}" for address in addresses)
    hosts.append(f"http://127.0.0.1:{port}")
    return hosts


def main() -> int:
    parser = argparse.ArgumentParser(description="Сборка данных для Mini App")
    parser.add_argument("--db", default=str(ROOT / "data" / "contacts.db"))
    parser.add_argument("--out", default=str(ROOT / "miniapp"))
    parser.add_argument("--key", default="", help="ключ шифрования; генерируется, если не задан")
    args = parser.parse_args()

    key = args.key or os.environ.get("CH_MINIAPP_KEY") or secrets.token_urlsafe(16)

    db_path = Path(args.db)
    if not db_path.exists():
        print(f"База не найдена: {db_path}")
        return 1

    out = Path(args.out)
    (out / "data").mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row

    def scalar(sql: str) -> int:
        row = conn.execute(sql).fetchone()
        return int(row[0]) if row else 0

    stats = {
        "contacts": scalar("SELECT COUNT(*) FROM contacts"),
        "items": scalar("SELECT COUNT(*) FROM items"),
        "links": scalar("SELECT COUNT(*) FROM contact_items"),
        "sources": scalar("SELECT COUNT(*) FROM sources"),
    }

    by_kind = [
        {"kind": row["kind"], "count": row["n"]}
        for row in conn.execute(
            "SELECT kind, COUNT(*) AS n FROM contacts GROUP BY kind ORDER BY n DESC"
        )
    ]

    by_platform = [
        {"platform": row["platform"], "count": row["n"]}
        for row in conn.execute(
            "SELECT platform, COUNT(*) AS n FROM sources GROUP BY platform ORDER BY n DESC"
        )
    ]

    top_chats = [
        {"title": row["title"] or row["key"], "key": row["key"], "count": row["n"]}
        for row in conn.execute(
            """
            SELECT COALESCE(NULLIF(s.title, ''), s.key) AS title, s.key, COUNT(ci.id) AS n
              FROM contact_items ci
              JOIN items   i ON i.id = ci.item_id
              JOIN sources s ON s.uid = i.source_uid
             GROUP BY s.uid
             ORDER BY n DESC
             LIMIT 12
            """
        )
    ]

    # Покрытие подписчиков: счётчик канала против найденных людей.
    try:
        sys.path.insert(0, str(ROOT / "scripts"))
        from serve_miniapp import coverage_rows  # noqa: PLC0415
    except Exception:  # noqa: BLE001 - снимок собираем и без этого
        coverage_rows = None
    coverage = coverage_rows(conn) if coverage_rows else []

    # Контакты в снапшот намеренно не попадают: дашборд показывает только
    # статистику и источники, а сами контакты выгружаются CSV-файлом
    # (его собирает scripts/serve_miniapp.py из локальной базы).
    #
    # hosts — адреса сервера сбора в локальной сети. Телефон не знает IP
    # компьютера, а 127.0.0.1 на телефоне — это сам телефон. С этими адресами
    # приложение может подключиться само и показать, куда открыться.
    snapshot = {
        "generated_at": __import__("datetime").datetime.now().isoformat(timespec="seconds"),
        "stats": stats,
        "by_kind": by_kind,
        "by_platform": by_platform,
        "top_chats": top_chats,
        "coverage": coverage,
        "hosts": collector_hosts(),
    }

    container = encrypt(
        json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), key
    )
    snapshot_path = out / "data" / "snapshot.enc.json"
    snapshot_path.write_text(json.dumps(container, ensure_ascii=False), encoding="utf-8")

    # Старый незашифрованный снимок и CSV на публичный сайт не выкладываем.
    for stale in (out / "data" / "snapshot.json", out / "data" / "contacts.csv"):
        if stale.exists():
            stale.unlink()

    (ROOT / "data" / "miniapp_key.txt").write_text(key + "\n", encoding="utf-8")

    print(f"Зашифрованный снимок: {snapshot_path} ({snapshot_path.stat().st_size} байт)")
    print(f"В снимке только статистика: контактов {stats['contacts']}, "
          f"источников {stats['sources']}, привязок {stats['links']}")
    print("Контакты в снимок не попадают — они выгружаются CSV через scripts/serve_miniapp.py")
    print("Ключ сохранён в data/miniapp_key.txt (в архив не попадает)")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
