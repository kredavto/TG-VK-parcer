"""Запуск https-туннеля до сервера сбора (cloudflared).

Нужен, чтобы Mini App на телефоне обращалась к серверу по https: публичный
странице запрещено ходить на http-адрес (смешанное содержимое), а адрес
компьютера в локальной сети может быть недоступен из-за VPN.

    python scripts/start_tunnel.py            # запустить туннель
    python scripts/start_tunnel.py --status   # показать текущий адрес
    python scripts/start_tunnel.py --stop     # остановить туннель

Адрес сохраняется в data/tunnel_url.txt: его отдаёт сервер сбора в /api/status
и кладёт в зашифрованный снимок, поэтому приложение знает, куда подключаться.

Программа cloudflared должна лежать в tools/cloudflared.exe
(скачать: https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe).
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
DATA = ROOT / "data"
LOG = DATA / "tunnel.log"
URL_FILE = DATA / "tunnel_url.txt"
PID_FILE = DATA / "tunnel.pid"

# Случайный поддомен quick-туннеля. api.trycloudflare.com — это служебный хост
# Cloudflare API, он тоже попадает в лог, поэтому его исключаем явно.
URL_PATTERN = re.compile(r"https://(?!(?:api|www)\.)[a-z0-9][a-z0-9-]*\.trycloudflare\.com")
FAIL_PATTERN = re.compile(r"failed to request quick Tunnel|error", re.IGNORECASE)


def cloudflared() -> Path:
    for name in ("cloudflared.exe", "cloudflared"):
        candidate = TOOLS / name
        if candidate.exists():
            return candidate
    raise SystemExit(
        "cloudflared не найден. Скачайте его в папку tools:\n"
        "  https://github.com/cloudflare/cloudflared/releases/latest/download/"
        "cloudflared-windows-amd64.exe"
    )


def read_url() -> str:
    return URL_FILE.read_text(encoding="utf-8").strip() if URL_FILE.exists() else ""


def stop() -> int:
    if not PID_FILE.exists():
        print("Туннель не запущен (нет data/tunnel.pid)")
        return 0
    pid = int(PID_FILE.read_text(encoding="utf-8").strip() or 0)
    try:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                       capture_output=True, text=True, timeout=30)
        print(f"Процесс {pid} остановлен")
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        print(f"Не удалось остановить {pid}: {exc}")
    PID_FILE.unlink(missing_ok=True)
    return 0


def rebuild_snapshot() -> None:
    """Пересобрать зашифрованный снимок: в нём лежит актуальный адрес туннеля."""
    key_file = DATA / "miniapp_key.txt"
    if not key_file.exists():
        print("  снимок не пересобран: нет data/miniapp_key.txt")
        return
    key = key_file.read_text(encoding="utf-8").strip()
    env = dict(os.environ, CH_MINIAPP_KEY=key)
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "build_miniapp.py"),
         "--db", str(ROOT / "data" / "contacts.db"), "--out", str(ROOT / "miniapp")],
        capture_output=True, text=True, env=env, cwd=str(ROOT), timeout=300,
    )
    if result.returncode == 0:
        print("  снимок пересобран — опубликуйте папку miniapp заново, чтобы телефон увидел адрес")
    else:
        print("  не удалось пересобрать снимок:", result.stderr.strip()[:300])


def start(port: int, attempts: int = 4) -> int:
    """Поднять туннель. Cloudflare периодически не отвечает на создание quick-туннеля,
    поэтому делаем несколько попыток, перезапуская процесс cloudflared."""
    for attempt in range(1, attempts + 1):
        address = ""
        for protocol in ("http2", "auto"):
            address = _try_start(port, protocol)
            if address:
                break
        if address:
            print("  проверяю, что адрес отвечает…")
            if address_works(address, timeout=60):
                break
            print("  адрес не отвечает (Cloudflare не соединился с краем) — повторяю")
            address = ""
        print(f"  попытка {attempt}/{attempts} не удалась")
        time.sleep(5)
    if not address:
        print("Туннель не поднялся — смотрите data/tunnel.log")
        return 1
    URL_FILE.write_text(address + "\n", encoding="utf-8")
    print("Туннель поднят:")
    print(f"  {address}")
    print(f"  Mini App: {address}/?key=<КЛЮЧ>")
    print("  адрес сохранён в data/tunnel_url.txt")
    rebuild_snapshot()
    return 0


def _try_start(port: int, protocol: str = "http2") -> str:
    binary = cloudflared()
    DATA.mkdir(parents=True, exist_ok=True)
    if PID_FILE.exists():
        stop()
    LOG.unlink(missing_ok=True)
    handle = LOG.open("w", encoding="utf-8")
    args = [str(binary), "tunnel", "--url", f"http://127.0.0.1:{port}", "--no-autoupdate"]
    if protocol and protocol != "auto":
        # QUIC (UDP 7844) часто блокируется сетью или VPN — HTTP/2 над TCP
        # работает почти везде.
        args += ["--protocol", protocol]
    process = subprocess.Popen(args, stdout=handle, stderr=subprocess.STDOUT, cwd=str(ROOT))
    PID_FILE.write_text(str(process.pid), encoding="utf-8")
    for _ in range(60):
        time.sleep(1)
        if LOG.exists():
            text = LOG.read_text(encoding="utf-8", errors="replace")
            found = URL_PATTERN.search(text)
            if found:
                print(f"  cloudflared PID {process.pid}")
                return found.group(0)
            if "failed to request quick Tunnel" in text:
                print("  Cloudflare не дал адрес (таймаут запроса) — перезапускаю")
                break
        if process.poll() is not None:
            print(f"  cloudflared завершился с кодом {process.returncode}")
            break
    try:
        process.terminate()
        process.wait(timeout=10)
    except (subprocess.TimeoutExpired, OSError):
        try:
            process.kill()
        except OSError:
            pass
    PID_FILE.unlink(missing_ok=True)
    return ""


def address_works(address: str, timeout: int = 60) -> bool:
    """Проверка, что через туннель отвечает сервер сбора.

    Cloudflare может выдать адрес, но не соединиться с краем (например, QUIC
    заблокирован) — телефон получит 530. Такой адрес использовать нельзя.
    """
    key_file = DATA / "miniapp_key.txt"
    key = key_file.read_text(encoding="utf-8").strip() if key_file.exists() else ""
    request = urllib.request.Request(address + "/api/status")
    if key:
        request.add_header("X-Token", key)
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                if response.status == 200:
                    return True
        except (urllib.error.URLError, OSError, ValueError):
            pass
        time.sleep(4)
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description="https-туннель до сервера сбора")
    parser.add_argument("--port", type=int, default=8899)
    parser.add_argument("--status", action="store_true", help="показать текущий адрес")
    parser.add_argument("--stop", action="store_true", help="остановить туннель")
    args = parser.parse_args()

    if args.status:
        url = read_url()
        print("адрес туннеля:", url or "туннель не запущен")
        return 0
    if args.stop:
        return stop()
    return start(args.port)


if __name__ == "__main__":
    sys.exit(main())
