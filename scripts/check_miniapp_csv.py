"""Проверка снапшота Mini App и CSV-выгрузки сервера сбора.

1. Снапшот (то, что уезжает на публичный сайт) не должен содержать контактов —
   в нём только статистика и источники.
2. CSV, который отдаёт сервер сбора, — единственный канал выгрузки контактов.
"""

from __future__ import annotations

import base64
import hashlib
import json
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: E402

CSV_FIELDS = [
    "kind", "normalized", "display", "name", "platform",
    "tg_username", "tg_user_id", "company", "website",
    "source_titles", "first_seen", "last_seen",
]


def decrypt(container: dict, passphrase: str) -> dict:
    salt = base64.b64decode(container["salt"])
    iv = base64.b64decode(container["iv"])
    data = base64.b64decode(container["data"])
    key = hashlib.pbkdf2_hmac(
        "sha256", passphrase.encode(), salt, container["iterations"], dklen=32
    )
    return json.loads(AESGCM(key).decrypt(iv, data, None))


def check_snapshot() -> int:
    key = (ROOT / "data" / "miniapp_key.txt").read_text(encoding="utf-8").strip()
    container = json.loads(
        (ROOT / "miniapp" / "data" / "snapshot.enc.json").read_text(encoding="utf-8")
    )
    data = decrypt(container, key)
    print("Снапшот:")
    print(f"  ключи: {sorted(data.keys())}")
    print(f"  статистика: {data['stats']}")
    print(f"  типов контактов: {len(data['by_kind'])}, источников: {len(data['by_platform'])}")
    print(f"  топ чатов: {len(data['top_chats'])}")
    if "contacts" in data:
        print("  !! в снапшоте есть контакты — их не должно быть на публичном сайте")
        return 1
    print("  контактов в снапшоте нет — ок")
    return 0


def server_headers() -> dict[str, str]:
    """Ключ доступа к серверу сбора — такой же, как у Mini App."""
    key_file = ROOT / "data" / "miniapp_key.txt"
    token = key_file.read_text(encoding="utf-8").strip() if key_file.exists() else ""
    return {"X-Token": token} if token else {}


def check_server(base: str) -> int:
    url = base.rstrip("/") + "/api/contacts.csv"
    request = urllib.request.Request(url, headers=server_headers())
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            raw = response.read().decode("utf-8-sig")
    except Exception as exc:  # noqa: BLE001
        print(f"CSV с сервера недоступен: {exc}")
        return 1

    import csv
    import io

    rows = list(csv.reader(io.StringIO(raw)))
    if not rows:
        print("CSV с сервера пуст")
        return 1
    header = rows[0]
    print(f"CSV с сервера: строк {len(rows) - 1}, колонки {len(header)}")
    print(f"  шапка: {header}")
    if header != CSV_FIELDS:
        print("  !! неожиданный набор колонок")
        return 1
    index = {name: position for position, name in enumerate(header)}
    phones = [row for row in rows[1:] if row and row[index["kind"]] == "phone"]
    bad = [row for row in phones if not row[index["normalized"]].startswith("+79")]
    print(f"  телефонов {len(phones)}, вне +79 — {len(bad)}")
    for row in bad[:5]:
        print("   !!", row[index["normalized"]])
    with_source = sum(1 for row in rows[1:] if row[index["source_titles"]].strip())
    print(f"  строк с названием источника: {with_source} из {len(rows) - 1}")
    return 1 if bad else 0


def check_xlsx(base: str) -> int:
    """Проверка XLSX-выгрузки: два листа, те же контакты, фильтр +79."""
    from openpyxl import load_workbook

    url = base.rstrip("/") + "/api/contacts.xlsx"
    request = urllib.request.Request(url, headers=server_headers())
    try:
        with urllib.request.urlopen(request, timeout=180) as response:
            payload = response.read()
    except Exception as exc:  # noqa: BLE001
        print(f"XLSX с сервера недоступен: {exc}")
        return 1

    import io

    workbook = load_workbook(io.BytesIO(payload), read_only=True)
    print(f"XLSX с сервера: листы {workbook.sheetnames}, размер {len(payload)} байт")
    if "Контакты" not in workbook.sheetnames:
        print("  !! нет листа «Контакты»")
        return 1
    sheet = workbook["Контакты"]
    rows = sheet.iter_rows(values_only=True)
    header = list(next(rows))
    index = {name: position for position, name in enumerate(header)}
    total = 0
    phones = 0
    bad = 0
    for row in rows:
        total += 1
        if row[index["kind"]] == "phone":
            phones += 1
            if not str(row[index["normalized"]] or "").startswith("+79"):
                bad += 1
    print(f"  строк {total}, телефонов {phones}, вне +79 — {bad}")
    return 1 if bad else 0


def main() -> int:
    result = check_snapshot()
    base = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8899"
    result |= check_server(base)
    result |= check_xlsx(base)
    return result


if __name__ == "__main__":
    sys.exit(main())
