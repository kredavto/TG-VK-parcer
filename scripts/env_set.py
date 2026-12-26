"""Upsert key=value pairs into the project .env file (secrets stay out of source).

Usage:  python scripts/env_set.py KEY=value [KEY=value ...]
Existing lines are replaced in place; new keys are appended.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV = ROOT / ".env"


def main(argv: list[str]) -> int:
    if not argv:
        print("Нет пар KEY=value")
        return 1

    pairs: list[tuple[str, str]] = []
    for item in argv:
        key, sep, value = item.partition("=")
        if not sep:
            print(f"Некорректная пара: {item!r}")
            return 1
        pairs.append((key.strip(), value.strip()))

    raw = ENV.read_text(encoding="utf-8-sig") if ENV.is_file() else ""
    lines = raw.splitlines()

    for key, value in pairs:
        replaced = False
        for index, line in enumerate(lines):
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            if stripped.partition("=")[0].strip() != key:
                continue
            lines[index] = f"{key}={value}"
            replaced = True
            break
        if not replaced:
            lines.append(f"{key}={value}")

    ENV.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Обновлено ключей: {', '.join(key for key, _ in pairs)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
