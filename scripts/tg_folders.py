"""Показать все папки Telegram с количеством чатов (MTProto).

Пример:  python scripts/tg_folders.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from contact_harvester.config import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")


def main() -> int:
    from telethon import functions  # type: ignore import-not-found

    from contact_harvester.sources.telegram import TelegramMTProtoSource

    source = TelegramMTProtoSource(
        api_id=int(os.environ.get("CH_TELEGRAM_API_ID", "0")),
        api_hash=os.environ.get("CH_TELEGRAM_API_HASH", ""),
        session_path=str(ROOT / "data" / "tg_user.session"),
    )

    async def _work() -> list[tuple[str, int]]:
        await source._ensure_connected()
        filters = await source._client(functions.messages.GetDialogFiltersRequest())
        rows: list[tuple[str, int]] = []
        for filt in filters.filters:
            if not hasattr(filt, "include_peers"):
                continue
            title = getattr(filt, "title", "")
            text = getattr(title, "text", None)
            title_text = text if isinstance(text, str) else str(title or "")
            rows.append((title_text, len(filt.include_peers or [])))
        return rows

    try:
        rows = source._run(_work())  # type: ignore[assignment]
    finally:
        source.close()

    for title, count in rows:
        print(f"{title}\t{count}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
