"""Подготовка «лёгкой» копии проекта для публикации (источник загружается в облако).

Полный каталог с базами данных слишком велик для лимита загрузки, поэтому
собираем копию только из исходников: код, скрипты, тесты, Mini App и документация.
Базы, сессии Telegram и .env в копию не попадают.

Пример:
    python scripts/stage_source.py
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STAGE = ROOT / ".deploy_src"

INCLUDE_DIRS = ("src", "scripts", "miniapp", "tests")
INCLUDE_FILES = ("README.md", "pyproject.toml", ".env.example")
SKIP_DIRS = {"__pycache__", ".pytest_cache", ".git"}
SKIP_SUFFIXES = {".pyc", ".pyo", ".session", ".db", ".sqlite", ".zip", ".png"}


def main() -> int:
    if STAGE.exists():
        shutil.rmtree(STAGE)
    STAGE.mkdir(parents=True)

    count = 0
    for name in INCLUDE_DIRS:
        source_dir = ROOT / name
        if not source_dir.is_dir():
            continue
        target_dir = STAGE / name
        shutil.copytree(
            source_dir,
            target_dir,
            ignore=shutil.ignore_patterns(*SKIP_DIRS, "*.pyc", "_tmp_*"),
        )
        count += sum(1 for _ in target_dir.rglob("*") if _.is_file())

    for name in INCLUDE_FILES:
        source_file = ROOT / name
        if source_file.is_file():
            shutil.copy2(source_file, STAGE / name)
            count += 1

    total = sum(f.stat().st_size for f in STAGE.rglob("*") if f.is_file())
    print(f"Подготовлена копия: {STAGE} ({count} файлов, {total / 1024:.0f} КБ)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
