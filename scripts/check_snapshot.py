"""Показывает, что лежит в зашифрованном снимке Mini App."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from check_miniapp_csv import decrypt  # noqa: E402


def main() -> int:
    key = (ROOT / "data" / "miniapp_key.txt").read_text(encoding="utf-8").strip()
    container = json.loads(
        (ROOT / "miniapp" / "data" / "snapshot.enc.json").read_text(encoding="utf-8")
    )
    data = decrypt(container, key)
    print("ключи:", sorted(data.keys()))
    print("hosts:", data.get("hosts"))
    print("stats:", data.get("stats"))
    print("контактов в снимке:", "есть" if "contacts" in data else "нет")
    return 0


if __name__ == "__main__":
    sys.exit(main())
