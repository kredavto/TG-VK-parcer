"""Проверка: сколько телефонов не проходят по префиксу CH_PHONE_PREFIXES."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from contact_harvester.config import load_config, load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")
cfg = load_config()
prefixes = tuple(cfg.phone_prefixes)

print(f"Разрешённые префиксы: {prefixes or 'все'}")

for name in ("vk.db", "tg.db", "contacts.db"):
    path = ROOT / "data" / name
    if not path.exists():
        continue
    conn = sqlite3.connect(str(path))
    rows = conn.execute(
        "SELECT kind, normalized FROM contacts WHERE kind = 'phone'"
    ).fetchall()
    bad = [(k, n) for k, n in rows if prefixes and not n.startswith(prefixes)]
    total = conn.execute("SELECT COUNT(*) FROM contacts").fetchone()[0]
    kinds = dict(
        conn.execute("SELECT kind, COUNT(*) FROM contacts GROUP BY kind").fetchall()
    )
    phones = [n for k, n in rows]
    print(f"\n{name}: контактов {total}, телефонов {len(phones)}")
    print("  по типам:", ", ".join(f"{k}={v}" for k, v in sorted(kinds.items())))
    if bad:
        print(f"  !! не проходят по префиксу: {len(bad)}")
        for k, n in bad[:15]:
            print("     -", n)
    else:
        print("  все телефоны проходят по префиксу")
    # Мессенджеры с номерами (viber:/whatsapp:) — внутри тоже телефон
    msg = conn.execute(
        "SELECT normalized FROM contacts WHERE kind = 'messenger'"
    ).fetchall()
    num_messengers = [
        m[0] for m in msg if m[0].split(":", 1)[0] in {"viber", "whatsapp"}
    ]
    bad_msg = [
        m for m in num_messengers if prefixes and not m.split(":", 1)[1].startswith(prefixes)
    ]
    print(
        f"  мессенджеров {len(msg)} (из них с номером телефона: {len(num_messengers)}), "
        f"с неподходящим номером: {len(bad_msg)}"
    )
    for m in bad_msg[:10]:
        print("     -", m)
    conn.close()
