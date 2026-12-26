"""Проверка, что на публичном сайте лежит актуальная версия Mini App."""

from __future__ import annotations

import sys
import urllib.request

URL = "https://vtgmp49rp2hvs.space.mcode.io/index.html"

MARKERS = [
    "showConnectHelp",
    "localPageUrl",
    "clearConnectHint",
    "openLocal",
    "connectHint",
    "X-Token",
    "apiConnect",
    "last_run",
    "downloadXlsx",
]


def main() -> int:
    raw = urllib.request.urlopen(URL, timeout=30).read()
    page = raw.decode("utf-8")
    print(f"размер: {len(page)} символов")
    missing = [marker for marker in MARKERS if marker not in page]
    for marker in MARKERS:
        print(f"  {'есть' if marker in page else 'НЕТ '}: {marker}")
    print("смешанное содержимое:", "есть" if "смешанное" in page else "НЕТ")
    print("кнопка подключения:", "есть" if "Подключить" in page else "НЕТ")
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main())
