"""Authorises a Telethon (MTProto) session through Telegram's QR login.

QR login needs no SMS/app code at all, so it is immune to the per-number
delivery limit Telegram applies to login codes. The user scans the QR with an
already-authorized Telegram app (phone) and confirms the sign-in.

The QR is served over a local HTTP page that refreshes itself, because the
token expires every ~25 seconds and Telethon has to export a new one.

Secrets are never printed.

Usage:  python scripts/tg_qr_login.py [--port 8777] [--timeout 600]
"""

from __future__ import annotations

import argparse
import asyncio
import io
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from contact_harvester.config import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

API_ID = os.environ.get("CH_TELEGRAM_API_ID", "")
API_HASH = os.environ.get("CH_TELEGRAM_API_HASH", "")
SESSION = ROOT / "data" / "tg_user"

PAGE = """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<title>Telegram QR - вход в Contact Harvester</title>
<style>
  body { background:#17212b; color:#fff; font-family:Segoe UI,Arial,sans-serif;
         display:flex; flex-direction:column; align-items:center;
         justify-content:center; height:100vh; margin:0; gap:18px; }
  h1 { font-size:20px; font-weight:600; margin:0; }
  p  { color:#a9b6c4; font-size:14px; margin:0; text-align:center; max-width:420px; }
  img { background:#fff; padding:14px; border-radius:12px; width:320px; height:320px; }
  code { color:#6ab3f3; font-size:12px; }
</style>
</head>
<body>
  <h1>Вход в Telegram по QR</h1>
  <img id="qr" src="/qr.png" alt="QR">
  <p>Откройте Telegram на телефоне &rarr; <b>Настройки</b> &rarr; <b>Устройства</b>
     &rarr; <b>Привязать устройство</b> и отсканируйте этот QR-код.
     Затем подтвердите вход.</p>
  <p>QR обновляется автоматически. Сессия: <code>data/tg_user.session</code></p>
<script>
  setInterval(function () {
    var img = document.getElementById('qr');
    img.src = '/qr.png?t=' + Date.now();
  }, 2000);
</script>
</body>
</html>
"""

_STATE = {"png": b"", "status": "ожидание сканирования"}


def _make_handler() -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:  # silence access log
            return

        def do_GET(self) -> None:  # noqa: N802
            if self.path.startswith("/qr.png"):
                png = _STATE["png"]
                self.send_response(200 if png else 503)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(png)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                if png:
                    self.wfile.write(png)
                return

            if self.path.startswith("/status"):
                body = _STATE["status"].encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            body = PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

    return Handler


def _render_qr(url: str) -> bytes:
    import segno  # type: ignore import-not-found

    buf = io.BytesIO()
    segno.make(url, error="m").save(buf, kind="png", scale=6, border=2)
    return buf.getvalue()


async def run_login(port: int, timeout: int) -> int:
    from telethon import TelegramClient, errors  # type: ignore import-not-found
    from telethon.tl import types  # type: ignore import-not-found

    SESSION.parent.mkdir(parents=True, exist_ok=True)
    client = TelegramClient(str(SESSION) + ".session", int(API_ID), API_HASH)

    server = ThreadingHTTPServer(("127.0.0.1", port), _make_handler())
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"QR-страница: http://127.0.0.1:{port}/")

    await client.connect()
    if await client.is_user_authorized():
        print("Сессия уже авторизована.")
        server.shutdown()
        await client.disconnect()
        return 0

    qr = await client.qr_login()
    deadline = asyncio.get_event_loop().time() + timeout

    try:
        while True:
            remaining = deadline - asyncio.get_event_loop().time()
            if remaining <= 0:
                print("Время ожидания истекло.")
                return 2

            _STATE["png"] = _render_qr(qr.url)
            _STATE["status"] = "ожидание сканирования"
            print(f"QR обновлён, жду подтверждения (осталось {int(remaining)} c).")

            try:
                user = await qr.wait(timeout=min(remaining, 25))
            except asyncio.TimeoutError:
                await qr.recreate()
                continue

            print(f"Вход выполнен: {user.first_name or ''} {user.last_name or ''} (id {user.id})")
            _STATE["status"] = "вход выполнен"
            return 0
    finally:
        server.shutdown()
        await client.disconnect()


def main() -> int:
    parser = argparse.ArgumentParser(description="Telegram QR login for Telethon")
    parser.add_argument("--port", type=int, default=8777)
    parser.add_argument("--timeout", type=int, default=600)
    args = parser.parse_args()

    if not (API_ID and API_HASH):
        print("Нужны CH_TELEGRAM_API_ID и CH_TELEGRAM_API_HASH в .env")
        return 1

    # A stale, never-registered auth key breaks the QR handshake.
    for suffix in ("", "-journal", "-shm", "-wal"):
        stale = Path(str(SESSION) + suffix)
        if stale.exists():
            stale.unlink()
            print(f"Удалён старый файл сессии: {stale.name}")

    try:
        return asyncio.run(run_login(args.port, args.timeout))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
