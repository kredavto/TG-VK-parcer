"""Супервизор сервера сбора: держит сервер и https-туннель живыми.

Проблема, которую он решает: сервер и туннель живут только пока работает
компьютер. После перезагрузки (или закрытия сессии) они умирали, и телефон
показывал «сервер недоступен», пока пользователь заново их не поднимал.

Супервизор:
  * запускает сервер сбора (scripts/serve_miniapp.py) и перезапускает его, если
    процесс упал;
  * запускает https-туннель (tools/cloudflared.exe) и перезапускает его, если
    процесс упал;
  * когда адрес туннеля меняется (Cloudflare выдаёт новый при каждом старте),
    сохраняет его в data/tunnel_url.txt, пересобирает зашифрованный снимок и
    обновляет кнопку меню бота — телефон открывает приложение по живому адресу;
  * всё пишет в data/supervisor.log.

Запуск:

    python scripts/supervisor.py            # работать, пока не остановят
    python scripts/supervisor.py --status   # что сейчас запущено
    python scripts/supervisor.py --stop     # остановить супервизор

Автозапуск в Windows — scripts/install_autostart.ps1 (задача «ContactHarvester»
на вход в систему).
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
DATA = ROOT / "data"
LOGS = DATA

SERVER_LOG = LOGS / "serve_miniapp.log"
SERVER_ERR_LOG = LOGS / "serve_miniapp.err.log"
TUNNEL_LOG = LOGS / "tunnel.log"
SUPERVISOR_LOG = LOGS / "supervisor.log"
URL_FILE = DATA / "tunnel_url.txt"
NGROK_URL_FILE = DATA / "ngrok_url.txt"
PID_FILE = DATA / "supervisor.pid"
KEY_FILE = DATA / "miniapp_key.txt"
TOPIC_FILE = DATA / "discovery_topic.txt"
#: Ключ для serveo. С зарегистрированным в аккаунте ключом туннель живёт, пока
#: живёт процесс; без ключа сервис обрывает анонимную сессию через 10 минут.
SERVEO_KEY = DATA / "serveo_key"
#: Второй ключ — для запасного туннеля. Serveo держит только одну сессию на
#: ключ: если основной и запасной используют один ключ, второй сеанс выбивает
#: первый (ssh завершается с кодом 1), и адрес в канале указывает на мёртвый
#: туннель — телефон видит «сервер недоступен». С отдельным ключом оба туннеля
#: живут одновременно.
SERVEO_BACKUP_KEY = DATA / "serveo_key2"
#: Токен ngrok. Если он задан, туннели поднимаются через ngrok: адрес держится,
#: пока живёт агент, — и не меняется каждые десять минут, как у serveo.
NGROK_TOKEN = ""


def _env_value(name: str) -> str:
    """Значение настройки: сначала окружение процесса, потом файл .env.

    Токен ngrok можно положить и в отдельный файл data/ngrok_token.txt —
    тогда секрет не проходит через переписку.
    """
    value = (os.environ.get(name) or "").strip()
    if value:
        return value
    token_file = DATA / "ngrok_token.txt"
    if name == "CH_NGROK_AUTHTOKEN" and token_file.exists():
        try:
            value = token_file.read_text(encoding="utf-8").strip()
            if value:
                return value
        except OSError:
            pass
    env_file = ROOT / ".env"
    if not env_file.exists():
        return ""
    try:
        for line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            if key.strip() == name:
                return val.strip().strip('"').strip("'")
    except OSError:
        return ""
    return ""


NGROK_TOKEN = _env_value("CH_NGROK_AUTHTOKEN")

#: Запускать сбор автоматически после перезапуска сервера сбора.
#: На сервере это нужно: после рестарта супервизора никто не нажмёт кнопку
#: в приложении, и база молчит. На Windows оставляем выключенным — там
#: сбор запускают из приложения.
AUTO_COLLECT = _env_value("CH_AUTO_COLLECT").lower() in ("1", "on", "yes")
#: Адрес ngrok в баннере: https://<слово>-<слово>@<поддомен>
NGROK_URL_PATTERN = re.compile(
    r"https://[a-z0-9][a-z0-9\-]*\."
    r"(?:ngrok-free\.app|ngrok-free\.dev|ngrok\.io|ngrok\.app|ngrok\.dev)"
)

# Каналы публикации живого адреса сервера. Основной ntfy.sh с этой машины
# не отвечает: TCP-соединение проходит, а TLS-рукопожатие зависает. Зеркало
# работает, поэтому оно первым, а ntfy.sh остаётся запасным — телефон может
# читать любой из двух.
DISCOVERY_SERVERS = ("https://ntfy.nerdvpn.de", "https://ntfy.sh")

# Случайный поддомен quick-туннеля. api.trycloudflare.com — служебный хост
# Cloudflare API, он тоже встречается в логе, поэтому исключён явно.
URL_PATTERN = re.compile(r"https://(?!(?:api|www)\.)[a-z0-9][a-z0-9-]*\.trycloudflare\.com")
#: Похож на настоящий публичный адрес — всё остальное в файл не пишем.
URL_OK = re.compile(r"^https://[a-z0-9][a-z0-9.\-]*(:\d+)?/?$", re.IGNORECASE)
PYTHON = sys.executable

# Сколько даём серверу на подъём после запуска: на загруженной машине старт
# занимает минуты, и медленный ответ — не «зависание».
SERVER_GRACE_SECONDS = 240
# Первая проверка — раньше, чем кончится льготный период: туннель должен
# подняться сразу, как только сервер ответил.
FIRST_HEALTH_DELAY = 30
# Сторожевой таймер: на перегруженной машине ответ может идти десятки секунд,
# поэтому спрашиваем терпеливо и перезапускаем только после четырёх отказов
# подряд — иначе супервизор сам бы ронял исправный сервер.
HEALTH_TIMEOUT = 30
HEALTH_FAILURES_LIMIT = 4
HEALTH_INTERVAL = 30
# Как часто перепроверяем уже живой туннель: Cloudflare иногда держит процесс,
# хотя адрес уже не соединяется с краем.
TUNNEL_CHECK_SECONDS = 300
# Запасной ssh-туннель проверяем чаще: сервис подставляет случайный домен
# и меняет его на лету, поэтому проверка раз в пять минут оставляла телефон
# на уже несуществующем адресе.
SSH_CHECK_INTERVAL = 45
# Пауза между попытками поднять туннель после неудачи (секунды). Cloudflare
# отвечает «429 Too Many Requests», если адреса запрашивать слишком часто, —
# поэтому после неудач ждём, а не долбим API.
TUNNEL_BACKOFF_SECONDS = (0, 45, 120, 300, 600)

#: Через сколько секунд пробовать запасной ssh-туннель снова, если он не ответил.
#: Без этого счётчика неудач запасной вариант отключался навсегда, а Cloudflare
#: для этого адреса уже не выдаёт новые туннели.
SSH_RETRY_SECONDS = 600

#: Начинать с запасного ssh-туннеля: полезно там, где Cloudflare больше не
#: выдаёт адреса (исчерпана квота с одного IP).
SSH_FIRST = os.environ.get("CH_SUPERVISOR_SSH_FIRST", "").strip() in ("1", "on", "yes")
#: Cloudflare quick-туннели с этого IP не работают: суточная квота исчерпана
#: («429 Too Many Requests», затем «1033»). Каждая попытка занимает минуты, а
#: супервизор из-за них перестаёт проверять сервер — поэтому вариант выключен
#: по умолчанию и включается переменной окружения.
CLOUDFLARE_ENABLED = os.environ.get("CH_SUPERVISOR_CLOUDFLARE", "").strip() in ("1", "on", "yes")
# Сколько раз ещё проверить адрес, который Cloudflare уже выдал, но он пока не
# отвечает: туннель поднимается с задержкой, а новый адрес Cloudflare даёт
# не чаще раза в минуту.
TUNNEL_EXTRA_CHECKS = 2
TUNNEL_EXTRA_WAIT = 20
#: Сколько раз проверяем запасной ssh-туннель перед тем, как его выбросить:
#: бесплатный тариф замедляет ответы до минуты, и одна неудачная проверка
#: ещё не значит, что туннель мёртв.
SSH_CHECK_ATTEMPTS = 3
#: Пауза между попытками проверки запасного туннеля, секунды.
SSH_CHECK_WAIT = 30


def log(message: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}"
    try:
        LOGS.mkdir(parents=True, exist_ok=True)
        with SUPERVISOR_LOG.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass
    print(line, flush=True)


def port_busy(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(1.0)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def read_url() -> str:
    """Живой адрес туннеля из файла.

    Файл иногда остаётся с BOM или с мусором (например, после правки в
    редакторе) — такой адрес нельзя ни публиковать, ни ставить в кнопку меню,
    поэтому проверяем вид адреса и отсекаем всё, что не похоже на https-ссылку.
    """
    if not URL_FILE.exists():
        return ""
    try:
        text = URL_FILE.read_text(encoding="utf-8-sig").strip()
    except OSError:
        return ""
    return text if URL_OK.match(text) else ""


def cloudflared() -> Path:
    for name in ("cloudflared.exe", "cloudflared"):
        candidate = TOOLS / name
        if candidate.exists():
            return candidate
    raise SystemExit(
        "cloudflared не найден в папке tools. Скачайте его:\n"
        "  https://github.com/cloudflare/cloudflared/releases/latest/download/"
        "cloudflared-windows-amd64.exe"
    )


# --- сервер сбора ---------------------------------------------------------

def start_server(port: int, limit: int) -> subprocess.Popen:
    LOGS.mkdir(parents=True, exist_ok=True)
    out = SERVER_LOG.open("w", encoding="utf-8")
    err = SERVER_ERR_LOG.open("w", encoding="utf-8")
    process = subprocess.Popen(
        [PYTHON, "-u", str(ROOT / "scripts" / "serve_miniapp.py"),
         "--host", "0.0.0.0", "--port", str(port), "--limit", str(limit)],
        stdout=out, stderr=err, cwd=str(ROOT),
    )
    log(f"сервер сбора запущен, PID {process.pid}, порт {port}")
    return process


def auto_collect(port: int, limit: int) -> None:
    """Попросить сервер начать сбор после перезапуска.

    Прогон живёт в памяти сервера: упал сервер — упал и прогон. Без этой
    просьбы после любого рестарта база молчит, пока в приложение не зайдёт
    человек.
    """
    key = KEY_FILE.read_text(encoding="utf-8").strip() if KEY_FILE.exists() else ""
    request = urllib.request.Request(f"http://127.0.0.1:{port}/api/collect?limit={limit}")
    if key:
        request.add_header("X-Token", key)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            if response.status == 200:
                log("автозапуск сбора: прогон начат")
            elif response.status == 409:
                log("автозапуск сбора: сбор уже идёт")
            else:
                log(f"автозапуск сбора: сервер ответил кодом {response.status}")
    except (urllib.error.URLError, OSError, ValueError) as exc:
        log(f"автозапуск сбора не сработал: {exc}")


def ensure_server(port: int, limit: int, state: dict) -> None:
    process = state.get("server")
    if process is not None and process.poll() is None:
        return
    if process is not None:
        log(f"сервер сбора упал (код {process.returncode}) — перезапускаю")
    if port_busy(port):
        # Порт мог остаться за только что убитым процессом — перепроверяем.
        for _ in range(5):
            time.sleep(1)
            if not port_busy(port):
                break
        if port_busy(port):
            # Сервер запущен кем-то ещё (например, вручную) — не мешаем ему.
            log(f"порт {port} уже занят — сервер запущен сторонне, слежу за портом")
            state["server"] = None
            state["server_external"] = True
            return
    time.sleep(2)
    state["server"] = start_server(port, limit)
    state["server_external"] = False
    if AUTO_COLLECT:
        # Сервер только что поднялся — дожидаемся ответа и сразу просим
        # его начать прогон: иначе после рестарта база молчит.
        for _ in range(20):
            if server_health(port, timeout=10):
                auto_collect(port, limit)
                break
            time.sleep(3)


def server_health(port: int, timeout: int = 15) -> bool:
    """Отвечает ли сервер сбора.

    Процесс может быть жив, но не принимать запросы (зависший поток, занятая
    блокировка). Телефон в таком случае получает «Failed to fetch», поэтому
    супервизор спрашивает настоящий /api/status — он показывает и то, что
    сервер отвечает, и то, что он не завис на базах.
    """
    key = KEY_FILE.read_text(encoding="utf-8").strip() if KEY_FILE.exists() else ""
    request = urllib.request.Request(f"http://127.0.0.1:{port}/api/status")
    if key:
        request.add_header("X-Token", key)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if response.status != 200:
                return False
            data = json.loads(response.read().decode("utf-8"))
            return bool(data.get("ok"))
    except (urllib.error.URLError, OSError, ValueError):
        return False


# --- https-туннель --------------------------------------------------------

def start_tunnel(port: int, protocol: str = "http2") -> subprocess.Popen:
    binary = cloudflared()
    LOGS.mkdir(parents=True, exist_ok=True)
    handle = TUNNEL_LOG.open("w", encoding="utf-8")
    args = [str(binary), "tunnel", "--url", f"http://127.0.0.1:{port}", "--no-autoupdate"]
    if protocol and protocol != "auto":
        args += ["--protocol", protocol]
    process = subprocess.Popen(args, stdout=handle, stderr=subprocess.STDOUT, cwd=str(ROOT))
    log(f"туннель запущен, PID {process.pid}, протокол {protocol}")
    return process


# --- запасной туннель через ssh --------------------------------------------
# Cloudflare бывает недоступен: адрес не выдаётся (429) или не отвечает (1033).
# Тогда поднимаем туннель через ssh-сервис — он работает на другой инфраструктуре.
SSH_LOG = LOGS / "ssh_tunnel.log"
#: Настоящий адрес туннеля. Сервис в баннере печатает ещё и панель управления
#: (https://admin.localhost.run) — она похожа на адрес, но отдаёт 404/502, и если
#: взять её, супервизор решит, что туннель мёртв, и убьёт живой процесс.
SSH_URL_PATTERN = re.compile(
    r"https://(?!(?:admin|www)\.)[a-z0-9][a-z0-9-]*\.(?:app\.lhr\.life|lhr\.life)"
)
#: Запасный вариант: старые адреса вида *.localhost.run.
SSH_URL_FALLBACK = re.compile(r"https://(?!(?:admin|www)\.)[a-z0-9][a-z0-9-]*\.localhost\.run")
SSH_HOST = "nokey@localhost.run"

# --- туннель через serveo ----------------------------------------------------
# Serveo отдаёт страницу целиком за доли секунды, тогда как бесплатный
# localhost.run ограничивает поток: страница в 60 КБ обрывалась на середине,
# и телефон показывал «сервер недоступен». Адрес у serveo постоянный (пока
# жив туннель), поэтому телефон не теряет ссылку каждые несколько минут.
SERVEO_HOST = "serveo.net"
#: Зарезервированный поддомен serveo. Если ключ зарегистрирован в аккаунте
#: serveo (консоль console.serveo.net, раздел Keys), сервис держит туннель, пока
#: жив ssh-сеанс, и адрес можно зафиксировать: ssh -R <имя>:80:127.0.0.1:<порт>.
#: Имя задаётся переменной окружения CH_SERVEO_HOSTNAME или файлом
#: data/serveo_hostname.txt — тогда адрес не меняется при перезапусках, и
#: телефон не теряет ссылку.
SERVEO_HOSTNAME_FILE = DATA / "serveo_hostname.txt"
SERVEO_HOSTNAME = os.environ.get("CH_SERVEO_HOSTNAME", "").strip()
if not SERVEO_HOSTNAME and SERVEO_HOSTNAME_FILE.exists():
    try:
        SERVEO_HOSTNAME = SERVEO_HOSTNAME_FILE.read_text(
            encoding="utf-8", errors="replace"
        ).strip()
    except OSError:
        SERVEO_HOSTNAME = ""
#: Запасное зарезервированное имя. Зарезервированное имя занимает один сеанс:
#: если основной и запасной туннели попросят одно и то же имя, serveo отдаст
#: второму сеансу адрес без сервера. Поэтому у запасного туннеля своё имя.
#: Держать ли запасной туннель serveo. Serveo держит только одну сессию на
#: аккаунт: новый сеанс вытесняет предыдущий. Запасной туннель
#: пересоздавался каждые 45-60 секунд и каждым разом выбивал основную
#: сессию — а в основной адрес вшит опубликованный Mini App. Второй канал
#: теперь ngrok: он работает рядом и сессии serveo не мешает.
SERVE_BACKUP = _env_value("CH_SUPERVISOR_SERVE_BACKUP").strip().lower() not in (
    "0", "off", "no", "false", "нет", "выкл")
SERVEO_BACKUP_HOSTNAME_FILE = DATA / "serveo_backup_hostname.txt"
SERVEO_BACKUP_HOSTNAME = os.environ.get("CH_SERVEO_BACKUP_HOSTNAME", "").strip()
if not SERVEO_BACKUP_HOSTNAME and SERVEO_BACKUP_HOSTNAME_FILE.exists():
    try:
        SERVEO_BACKUP_HOSTNAME = SERVEO_BACKUP_HOSTNAME_FILE.read_text(
            encoding="utf-8", errors="replace"
        ).strip()
    except OSError:
        SERVEO_BACKUP_HOSTNAME = ""
#: Адрес serveo в баннере: https://<id>-<ip>.serveousercontent.com
SERVEO_URL_PATTERN = re.compile(
    r"https://(?!(?:admin|www)\.)[a-z0-9][a-z0-9-]*\.serveousercontent\.com"
)
#: Публичный IP serveo: локальный резолвер отдаёт заглушку (0.0.0.0), поэтому
#: подключаемся по адресу, который сервис публикует в DNS.
SERVEO_IP = "37.27.37.254"
#: Сколько ждём, пока serveo назовёт свой адрес. На пустой машине адрес
#: появляется за 10 секунд, но под нагрузкой сервис отвечает минуту и дольше.
SERVEO_ADDRESS_TIMEOUT = 180
#: Пауза перед следующей попыткой serveo. Он — основной вариант, поэтому
#: ждать десять минут (как для запасного туннеля) слишком долго: телефон
#: всё это время остаётся без сервера.
SERVEO_RETRY_SECONDS = 90
#: Пауза после падения сеанса serveo, секунды. Новый сеанс с тем же
#: зарезервированным именем вытесняет старый, а край serveo какое-то время
#: отдаёт 502. Без паузы адрес «мигает» 502-ами часами.
SERVEO_RESTART_PAUSE = 60

#: Пауза перед перезапуском второго канала (ngrok), секунды.
NGROK_RESTART_PAUSE = 30
#: Минимальный размер страницы Mini App, скачанной через туннель. Бесплатный
#: localhost.run режет поток: страница в 60 КБ обрывалась на 6 КБ, и телефон
#: показывал «сервер недоступен». Такой адрес публиковать нельзя.
MIN_PAGE_BYTES = 12000
#: Процессы ssh-туннелей, которые мы сами запускали: их нужно гасить, когда
#: поднимаем новый, иначе они копятся и делят адрес.
SSH_PROCESSES: list[subprocess.Popen] = []

#: Процессы агента ngrok: второй канал. Он в своём списке, потому что
#: переподъём serveo гасит весь SSH_PROCESSES, и второй канал умирал бы
#: вместе с ним.
NGROK_PROCESSES: list[subprocess.Popen] = []


def kill_stale_ssh_tunnels(keep: set[int] | None = None) -> None:
    """Гасим старые ssh-туннели, кроме тех, что держим сами.

    Сервис держит только один активный туннель на адрес: если соединений
    несколько, лишние получают адрес без сервера (телефон видит 502). Гасим
    только наши туннели — по строке запуска, чтобы не задеть чужие ssh-сессии.
    Процессы из keep не трогаем: их мы держим намеренно (запасной туннель).
    """
    spared = "".join(f" -and $_.ProcessId -ne {pid}" for pid in sorted(keep or ()))
    script = (
        "Get-CimInstance Win32_Process -Filter \"Name='ssh.exe'\" | "
        "Where-Object { ($_.CommandLine -like '*localhost.run*' -or "
        "$_.CommandLine -like '*serveo.net*')" + spared + " } | "
        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"
    )
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-Command", script],
            capture_output=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def start_ssh_tunnel(port: int) -> tuple[subprocess.Popen, Path]:
    LOGS.mkdir(parents=True, exist_ok=True)
    # Живые туннели, которые мы держим, не трогаем: и основной, и запасной.
    kill_stale_ssh_tunnels({p.pid for p in SSH_PROCESSES if p.poll() is None})
    # Свой лог на каждый процесс: в общем файле адреса разных запусков
    # накладываются друг на друга, и проверка берёт чужой адрес.
    path = LOGS / f"ssh_tunnel_{int(time.time())}.log"
    handle = path.open("w", encoding="utf-8")
    args = [
        "ssh",
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "ServerAliveInterval=30",
        "-o",
        "ExitOnForwardFailure=yes",
        "-R",
        f"80:127.0.0.1:{port}",
        SSH_HOST,
    ]
    process = subprocess.Popen(args, stdout=handle, stderr=subprocess.STDOUT, cwd=str(ROOT))
    for old in SSH_PROCESSES:
        try:
            old.kill()
        except OSError:
            pass
    SSH_PROCESSES.clear()
    SSH_PROCESSES.append(process)
    # Старые логи прошлых туннелей больше не нужны: в них лежат адреса,
    # которые уже не работают.
    for stale in LOGS.glob("ssh_tunnel_*.log"):
        if stale != path:
            try:
                stale.unlink()
            except OSError:
                pass
    log(f"запасной туннель (ssh) запущен, PID {process.pid}")
    return process, path


def start_serveo_tunnel(
    port: int,
    keep: list[subprocess.Popen] | None = None,
    tag: str = "serveo_tunnel",
    label: str = "туннель (serveo)",
) -> tuple[subprocess.Popen, Path]:
    """Поднимаем туннель через serveo.

    Serveo отдаёт страницу целиком за доли секунды и держит адрес, пока жив
    процесс. Локальный резолвер отдаёт для serveo.net заглушку, поэтому
    подключаемся по публичному IP, а имя хоста оставляем для проверки ключа.

    Процессы из keep не гасим — так поднимается запасной туннель, не мешая
    основному. Ключ у запасного туннеля свой: serveo держит одну сессию на
    ключ, и второй сеанс с тем же ключом выбивает первый.
    """
    LOGS.mkdir(parents=True, exist_ok=True)
    spared = {p.pid for p in (keep or []) if p.poll() is None}
    kill_stale_ssh_tunnels(spared)
    path = LOGS / f"{tag}_{int(time.time())}.log"
    handle = path.open("w", encoding="utf-8")
    args = [
        "ssh",
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "UserKnownHostsFile=NUL",
        "-o",
        "ServerAliveInterval=30",
        "-o",
        "ExitOnForwardFailure=yes",
        "-o",
        f"HostName={SERVEO_IP}",
    ]
    # Основной туннель — на основном ключе, запасной — на втором. Иначе
    # serveo закрывает одну из сессий, и адрес в канале указывает в пустоту.
    is_backup = tag == "serveo_backup"
    key_file = SERVEO_BACKUP_KEY if is_backup else SERVEO_KEY
    if not key_file.exists() and is_backup:
        key_file = SERVEO_KEY
    if key_file.exists():
        # Ключ, зарегистрированный в бесплатном аккаунте serveo: с ним туннель
        # живёт, пока живёт процесс, — без него сервис рвёт анонимную сессию
        # через десять минут.
        args += ["-i", str(key_file), "-o", "IdentitiesOnly=yes"]
    hostname = SERVEO_BACKUP_HOSTNAME if is_backup else SERVEO_HOSTNAME
    args += [
        "-R",
        (
            f"{hostname}:80:127.0.0.1:{port}"
            if hostname
            else f"80:127.0.0.1:{port}"
        ),
        SERVEO_HOST,
    ]
    process = subprocess.Popen(args, stdout=handle, stderr=subprocess.STDOUT, cwd=str(ROOT))
    for old in SSH_PROCESSES:
        if old.pid in spared or old.pid == process.pid:
            continue
        try:
            old.kill()
        except OSError:
            pass
    SSH_PROCESSES[:] = [
        old for old in SSH_PROCESSES if old.poll() is None and old.pid != process.pid
    ] + [process]
    for stale in LOGS.glob(f"{tag}_*.log"):
        if stale != path:
            try:
                stale.unlink()
            except OSError:
                pass
    log(f"{label} запущен, PID {process.pid}")
    return process, path


def ngrok_binary() -> Path | None:
    """Ищем агент ngrok: в tools/, в PATH или в папке winget.

    Сначала ищем v3 (ngrok_v3.exe): он умеет статический домен и новый
    формат токена. Агент v2 (ngrok.exe) — запасной вариант: он тоже работает
    с токеном, но не умеет закреплённый адрес.
    """
    for name in ("ngrok_v3.exe", "ngrok.exe", "ngrok"):
        candidate = TOOLS / name
        if candidate.exists():
            return candidate
    found = shutil.which("ngrok")
    if found:
        return Path(found)
    packages = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Packages"
    if packages.exists():
        for candidate in packages.glob("Ngrok.Ngrok*/ngrok.exe"):
            return candidate
    return None


def ngrok_config_dir() -> Path:
    """Каталог с конфигом агента ngrok.

    На Windows это LOCALAPPDATA\\ngrok, на Linux — ~/.config/ngrok.
    Раньше каталог считался от LOCALAPPDATA, которого на сервере нет:
    путь получался относительным, а агент запускался без "--config",
    и токен до него не доходил вовсе.
    """
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        return Path(local_app_data) / "ngrok"
    return Path.home() / ".config" / "ngrok"


def start_ngrok_tunnel(
    port: int, exclusive: bool = True
) -> tuple[subprocess.Popen, Path]:
    """Туннель через ngrok.

    Адрес ngrok держится, пока живёт агент, — в отличие от serveo, который
    рвёт анонимную сессию каждые десять минут. Токен берётся из настроек
    (CH_NGROK_AUTHTOKEN) или из файла data/ngrok_token.txt.

    Токен передаём через конфиг-файл агента, а не аргументом командной строки:
    иначе он виден в списке процессов любому пользователю машины.
    """
    binary = ngrok_binary()
    if binary is None:
        raise SystemExit("ngrok не найден: поставьте агент (winget install Ngrok.Ngrok)")
    LOGS.mkdir(parents=True, exist_ok=True)
    config_dir = ngrok_config_dir()
    config_dir.mkdir(parents=True, exist_ok=True)
    config = config_dir / "ngrok.yml"
    try:
        config.write_text(
            # В формате v3 токен лежит в секции agent: корневой authtoken
            # агент больше не понимает и отказывается читать конфиг.
            "version: \"3\"\nagent:\n    authtoken: " + NGROK_TOKEN + "\n",
            encoding="utf-8",
        )
        config.chmod(0o600)
    except OSError:
        pass
    path = LOGS / f"ngrok_tunnel_{int(time.time())}.log"
    handle = path.open("w", encoding="utf-8")
    args = [
        str(binary),
        "http",
        str(port),
        "--config",
        str(config),
        "--log=stdout",
        "--log-format=logfmt",
    ]
    process = subprocess.Popen(args, stdout=handle, stderr=subprocess.STDOUT, cwd=str(ROOT))
    if exclusive:
        # Основной туннель вытесняет прежний: адрес один, а вторая сессия с
        # тем же именем serveo нежизнеспособна.
        for old in SSH_PROCESSES:
            try:
                old.kill()
            except OSError:
                pass
        SSH_PROCESSES.clear()
    # Агент живёт в своём списке: основной туннель serveo при переподъёме
    # гасит все процессы из SSH_PROCESSES, и второй канал умирал бы вместе
    # с ним (код -9), а его адрес менялся бы каждые полминуты.
    NGROK_PROCESSES.append(process)
    for stale in LOGS.glob("ngrok_tunnel_*.log"):
        if stale != path:
            try:
                stale.unlink()
            except OSError:
                pass
    log(f"туннель (ngrok) запущен, PID {process.pid}")
    return process, path


def ngrok_channel(port: int, state: dict) -> str:
    """Второй канал: ngrok работает рядом с основным туннелем.

    Serveo остаётся основным адресом — он постоянный и вшит в ссылку
    приложения, — а ngrok поднимается параллельно: если serveo погаснет,
    сервер всё равно доступен по адресу ngrok.
    """
    log("поднимаю второй канал (ngrok)")
    process, ngrok_log = start_ngrok_tunnel(port, exclusive=False)
    state["ngrok_process"] = process
    state["ngrok_log"] = ngrok_log
    address = ""
    deadline = time.time() + 60
    while time.time() < deadline:
        time.sleep(2)
        address = ngrok_log_address(ngrok_log)
        if address:
            break
        if process.poll() is not None:
            log("агент ngrok завершился — адреса не будет")
            return ""
    if not address:
        log("ngrok не дал адрес")
        return ""
    state["ngrok_url"] = address
    try:
        NGROK_URL_FILE.write_text(address + "\n", encoding="utf-8")
    except OSError:
        pass
    log(f"второй канал (ngrok): {address}")
    return address


def ensure_ngrok_channel(port: int, state: dict) -> None:
    """Держать второй канал (ngrok) живым."""
    if not NGROK_TOKEN:
        return
    process = state.get("ngrok_process")
    if process is not None and process.poll() is None:
        return
    if process is not None:
        log(f"второй канал (ngrok) упал (код {process.returncode}) — поднимаю заново")
        state["ngrok_next_attempt"] = time.time() + NGROK_RESTART_PAUSE
        NGROK_PROCESSES[:] = [p for p in NGROK_PROCESSES if p.pid != process.pid]
    if time.time() < float(state.get("ngrok_next_attempt") or 0):
        return
    if not server_health(port, timeout=20):
        return
    ngrok_channel(port, state)


def ngrok_log_address(path: Path | None) -> str:
    """Адрес ngrok-туннеля из его лога."""
    if not path:
        return ""
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    found = NGROK_URL_PATTERN.search(text)
    return found.group(0) if found else ""


def ngrok_address(port: int, state: dict) -> str:
    """Поднимаем ngrok-туннель и возвращаем его адрес."""
    log("поднимаю туннель (ngrok)")
    process, ngrok_log = start_ngrok_tunnel(port)
    state["tunnel"] = process
    state["tunnel_kind"] = "ngrok"
    state["ngrok_log"] = ngrok_log
    address = ""
    deadline = time.time() + 60
    while time.time() < deadline:
        time.sleep(2)
        address = ngrok_log_address(ngrok_log)
        if address:
            break
        if process.poll() is not None:
            break
    if not address:
        log("ngrok не дал адрес")
        return ""
    if not address_works(address, timeout=60):
        log("туннель (ngrok) не отвечает")
        try:
            process.kill()
        except OSError:
            pass
        return ""
    return address


def ensure_backup_tunnel(port: int, state: dict) -> str:
    """Держим второй туннель serveo про запас.

    Анонимная сессия serveo живёт десять минут, и в промежутке между её
    смертью и поднятием новой телефон остаётся без сервера. Второй туннель,
    запущенный со сдвигом, этот промежуток перекрывает: живой адрес есть
    почти всегда, а страница перебирает адреса из канала.
    """
    backup = state.get("backup") or {}
    process = backup.get("process")
    address = str(backup.get("address") or "")
    if process is not None and process.poll() is None:
        if address and address_works(address, timeout=30):
            return address
        log("запасной туннель перестал отвечать — поднимаю новый")
    # Новый сеанс serveo вытесняет предыдущий, а край какое-то время отдаёт
    # 502: без паузы запасной адрес тоже «мигает».
    next_attempt = float(backup.get("next_attempt") or 0)
    if next_attempt and time.time() < next_attempt:
        return address
    primary = state.get("tunnel")
    keep = [primary] if isinstance(primary, subprocess.Popen) else []
    process, log_path = start_serveo_tunnel(
        port, keep=keep, tag="serveo_backup", label="запасной туннель (serveo)"
    )
    address = ""
    deadline = time.time() + 60
    while time.time() < deadline:
        time.sleep(2)
        address = serveo_log_address(log_path)
        if address:
            break
        if process.poll() is not None:
            break
    state["backup"] = {
        "process": process,
        "log": log_path,
        "address": address,
        "next_attempt": time.time() + SERVEO_RESTART_PAUSE,
    }
    if address:
        log(f"запасной адрес туннеля: {address}")
        publish_address(address)
    else:
        log("запасной туннель не дал адрес")
    return address


def serveo_log_address(path: Path | None) -> str:
    """Адрес serveo-туннеля из его лога."""
    if not path:
        return ""
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    found = SERVEO_URL_PATTERN.search(text)
    return found.group(0) if found else ""


def ssh_log_address(path: Path | None) -> str:
    """Текущий адрес запасного туннеля из его лога.

    Сервис подставляет случайный домен и меняет его на лету: старый адрес
    помечается как удалённый («tunnel ... removed»), а рядом появляется новый.
    Поэтому берём последнее упоминание адреса, а не первое — иначе в кнопку
    и в канал уходит адрес, который уже не работает.
    """
    if not path:
        return ""
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    matches = SSH_URL_PATTERN.findall(text) or SSH_URL_FALLBACK.findall(text)
    return matches[-1] if matches else ""


def wait_for_ssh_address(
    process: subprocess.Popen, path: Path, timeout: int = 90
) -> str:
    """Ждём, пока ssh-сервис назовёт свой адрес."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(2)
        found = ssh_log_address(path)
        if found:
            return found
        if process.poll() is not None:
            return ""
    return ""


def tunnel_address() -> str:
    if not TUNNEL_LOG.exists():
        return ""
    text = TUNNEL_LOG.read_text(encoding="utf-8", errors="replace")
    found = URL_PATTERN.search(text)
    return found.group(0) if found else ""


def wait_for_address(process: subprocess.Popen, timeout: int = 60) -> str:
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(1)
        address = tunnel_address()
        if address:
            return address
        if process.poll() is not None:
            return ""
    return ""


def address_works(address: str, timeout: int = 90) -> bool:
    """Проверка, что через туннель действительно отвечает сервер сбора.

    Cloudflare может выдать адрес, но не соединиться с краем (например, QUIC
    заблокирован сетью) — тогда телефон получит 530. Такой адрес в кнопку меню
    бота ставить нельзя.
    """
    key = KEY_FILE.read_text(encoding="utf-8").strip() if KEY_FILE.exists() else ""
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


def address_works_via_public_dns(address: str, timeout: int = 60) -> bool:
    """Проверка адреса через публичный DNS.

    Домены запасного туннеля локальный резолвер (или VPN) отправляет в никуда,
    поэтому IP спрашиваем у публичного DNS и подключаемся к нему с правильным
    именем сервера — так адрес проверяется так же, как его увидит телефон.

    Туннель регистрируется не сразу, поэтому проверка повторяется, пока не кончится
    время ожидания.
    """
    host = urlparse(address).hostname or ""
    if not host:
        return False
    key = KEY_FILE.read_text(encoding="utf-8").strip() if KEY_FILE.exists() else ""
    headers = {"Host": host}
    if key:
        headers["X-Token"] = key
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(
                f"https://dns.google/resolve?name={host}&type=A", timeout=30
            ) as response:
                answer = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, OSError, ValueError):
            time.sleep(5)
            continue
        addresses = [
            item["data"] for item in (answer.get("Answer") or []) if item.get("type") == 1
        ]
        for ip in addresses:
            try:
                context = ssl_context()
                with socket.create_connection((ip, 443), timeout=60) as raw:
                    with context.wrap_socket(raw, server_hostname=host) as tls:
                        connection = http.client.HTTPSConnection(
                            host, timeout=120, context=context
                        )
                        connection.sock = tls
                        connection.request("GET", "/api/status", headers=headers)
                        response = connection.getresponse()
                        response.read()
                        if response.status == 200:
                            return True
            except (OSError, ValueError, http.client.HTTPException):
                continue
        time.sleep(5)
    return False


def page_loads_fully(address: str, timeout: int = 40) -> bool:
    """Отдаётся ли страница Mini App целиком.

    Бесплатный запасной туннель режет поток: страница в 60 КБ обрывалась
    на 6 КБ, и телефон показывал «сервер недоступен». Такой адрес публиковать
    нельзя — лучше подождать и поднять нормальный туннель.
    """
    deadline = time.time() + timeout
    while True:
        if _page_size(address) >= MIN_PAGE_BYTES:
            return True
        if time.time() >= deadline:
            return False
        time.sleep(5)


def _page_size(address: str, timeout: int = 30) -> int:
    """Сколько байт страницы пришло через туннель (0 — не пришло ничего)."""
    request = urllib.request.Request(address + "/", headers={"Accept-Encoding": "gzip"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return len(response.read())
    except (urllib.error.URLError, OSError, ValueError):
        # Локальный резолвер (или VPN) этот домен не отдаёт — спрашиваем
        # публичный DNS и подключаемся к нему с правильным именем сервера.
        return _page_size_via_public_dns(address, "/", timeout)


def _page_size_via_public_dns(address: str, path: str = "/", timeout: int = 60) -> int:
    """Размер страницы через публичный DNS — так адрес увидит телефон."""
    host = urlparse(address).hostname or ""
    if not host:
        return 0
    try:
        with urllib.request.urlopen(
            f"https://dns.google/resolve?name={host}&type=A", timeout=30
        ) as response:
            answer = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError):
        return 0
    addresses = [
        item["data"] for item in (answer.get("Answer") or []) if item.get("type") == 1
    ]
    headers = {"Host": host, "Accept-Encoding": "gzip"}
    for ip in addresses:
        try:
            context = ssl_context()
            with socket.create_connection((ip, 443), timeout=timeout) as raw:
                with context.wrap_socket(raw, server_hostname=host) as tls:
                    connection = http.client.HTTPSConnection(
                        host, timeout=timeout, context=context
                    )
                    connection.sock = tls
                    connection.request("GET", path, headers=headers)
                    response = connection.getresponse()
                    return len(response.read())
        except (OSError, ValueError, http.client.HTTPException):
            continue
    return 0


def ssl_context() -> ssl.SSLContext:
    """Контекст TLS, которому доверяют каналы публикации.

    Системный магазин сертификатов на этой машине не признаёт издателя
    зеркала ntfy, и публикация в него падала с ошибкой проверки. Пакет
    certifi (если установлен) содержит актуальный набор корней, поэтому
    пробуем его, а при его отсутствии берём системный.
    """
    try:
        import certifi  # type: ignore import-not-found

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:  # noqa: BLE001 - certifi может быть не установлен
        return ssl.create_default_context()


def rebuild_snapshot() -> None:
    if not KEY_FILE.exists():
        log("снимок не пересобран: нет data/miniapp_key.txt")
        return
    key = KEY_FILE.read_text(encoding="utf-8").strip()
    env = dict(os.environ, CH_MINIAPP_KEY=key)
    result = subprocess.run(
        [PYTHON, str(ROOT / "scripts" / "build_miniapp.py"),
         "--db", str(ROOT / "data" / "contacts.db"), "--out", str(ROOT / "miniapp")],
        capture_output=True, text=True, env=env, cwd=str(ROOT), timeout=600,
    )
    if result.returncode == 0:
        log("снимок пересобран с новым адресом туннеля")
    else:
        log("снимок не пересобран: " + result.stderr.strip()[:200])


def update_menu_button() -> None:
    """Кнопка меню бота должна вести на живой адрес туннеля."""
    result = subprocess.run(
        [PYTHON, str(ROOT / "scripts" / "bot_menu.py"), "--set", "--text", "Контакты"],
        capture_output=True, text=True, cwd=str(ROOT), timeout=120,
    )
    output = (result.stdout or "").strip().splitlines()
    if result.returncode == 0:
        log("кнопка меню бота обновлена: " + (output[-1] if output else "ок"))
    else:
        log("не удалось обновить кнопку меню: " + ((result.stderr or "")[:200] or "ошибка"))


def publish_address(address: str) -> None:
    """Опубликовать адрес сервера в каналы: их читает Mini App на телефоне.

    Сообщения ntfy живут 12 часов, поэтому адрес перепубликовывается ещё и по
    таймеру — иначе после долгого простоя канал окажется пустым.

    Каналов два: ntfy.sh — стандартный, его читает телефон; зеркало ntfy.nerdvpn.de
    страхует, если ntfy.sh с телефона недоступен. Шлём в оба — какой из них читает
    телефон, узнать нельзя, а лишняя публикация ничего не стоит.
    """
    if not TOPIC_FILE.exists():
        return
    topic = TOPIC_FILE.read_text(encoding="utf-8").strip()
    if not topic:
        return
    for server in DISCOVERY_SERVERS:
        for attempt in range(1, 3):
            if _publish_via_curl(server, topic, address):
                log(f"адрес опубликован в канал {server}/{topic}")
                break
            if attempt == 2 and _publish_via_urllib(server, topic, address):
                log(f"адрес опубликован в канал {server}/{topic}")
                break
            if attempt == 1:
                log(f"канал {server} не ответил — пробую ещё раз")


def _publish_via_curl(server: str, topic: str, address: str) -> bool:
    """Публикация через curl.

    С ntfy.sh TLS-рукопожатие на Python-клиенте виснет (таймаут), хотя curl
    договаривается за полсекунды. Телефон читает ntfy.sh, поэтому публиковать
    туда обязаны — иначе в канале лежит мёртвый адрес.
    """
    try:
        result = subprocess.run(
            [
                "curl.exe", "-s", "-o", "NUL", "-w", "%{http_code}", "-m", "15",
                "-H", "Title: Contact Harvester", "--data-raw", address,
                f"{server}/{topic}",
            ],
            capture_output=True, text=True, timeout=40,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.stdout.strip().endswith("200")


def _publish_via_urllib(server: str, topic: str, address: str) -> bool:
    """Публикация через urllib — запасной путь, если curl недоступен."""
    try:
        request = urllib.request.Request(
            f"{server}/{topic}",
            data=address.encode("utf-8"),
            # Заголовок Cache: no здесь недопустим — без кэша страница на
            # телефоне не сможет прочитать адрес через ?poll=1.
            headers={"Title": "Contact Harvester"},
        )
        with urllib.request.urlopen(request, timeout=12, context=ssl_context()) as response:
            return response.status == 200
    except (urllib.error.URLError, OSError):
        return False


def address_alive(address: str, timeout: int = 25) -> bool:
    """Отвечает ли адрес прямо сейчас.

    Cloudflare иногда отдаёт адрес, который через минуту уже отвечает «530»:
    края не хватает. Публиковать такой адрес нельзя — телефон пойдёт в никуда.
    """
    host = urlparse(address).hostname or ""
    if host.endswith(("lhr.life", "localhost.run")):
        # Адрес запасного туннеля локальный резолвер не отдаёт — проверяем
        # его через публичный DNS, как это сделает телефон.
        return address_works_via_public_dns(address, timeout=60)
    return address_works(address, timeout=timeout)

def apply_address(address: str) -> None:
    address = address.strip()
    if not URL_OK.match(address):
        # Мусор в адресе хуже, чем его отсутствие: телефон пойдёт не туда.
        log(f"адрес выглядит неверно — не публикую: {address[:60]!r}")
        return
    if not address_alive(address):
        # Адрес погас сразу после проверки (Cloudflare без края) — оставляем
        # прежний, он может ещё работать.
        log(f"адрес не отвечает — не публикую: {address[:60]}")
        return
    if not page_loads_fully(address, timeout=60):
        # Страница обрывается на середине — телефон получит битый Mini App.
        # Лучше подождать и поднять туннель, который отдаёт страницу целиком.
        log(f"страница обрывается — не публикую: {address[:60]}")
        return
    URL_FILE.write_text(address + "\n", encoding="utf-8")
    log(f"адрес туннеля: {address}")
    rebuild_snapshot()
    update_menu_button()
    publish_address(address)


def serveo_address(port: int, state: dict) -> str:
    """Туннель через serveo: поднимаем и возвращаем рабочий адрес.

    Serveo — основной вариант: страница проходит за доли секунды целиком,
    а адрес не меняется, пока жив процесс.
    """
    log("поднимаю туннель (serveo)")
    backup = state.get("backup") or {}
    keep = [backup["process"]] if isinstance(backup.get("process"), subprocess.Popen) else []
    process, serveo_log = start_serveo_tunnel(port, keep=keep)
    state["tunnel"] = process
    state["tunnel_kind"] = "serveo"
    state["serveo_log"] = serveo_log
    address = ""
    # Две попытки: сервис бывает нетороплив, а повисший ssh-сеанс надо гасить —
    # иначе следующий сеанс адрес не выдаст.
    for attempt in range(1, 4):
        deadline = time.time() + SERVEO_ADDRESS_TIMEOUT // 2
        while time.time() < deadline:
            time.sleep(2)
            address = serveo_log_address(serveo_log)
            if address:
                break
            if process.poll() is not None:
                break
        if address:
            break
        log(f"serveo не дал адрес (попытка {attempt}/2)")
        try:
            process.kill()
        except OSError:
            pass
        if attempt < 3:
            process, serveo_log = start_serveo_tunnel(port)
            state["tunnel"] = process
            state["serveo_log"] = serveo_log
    if not address:
        state["serveo_failures"] = int(state.get("serveo_failures") or 0) + 1
        state["serveo_next_attempt"] = time.time() + SERVEO_RETRY_SECONDS
        return ""
    if not address_works(address, timeout=150):
        log("туннель (serveo) не отвечает")
        state["serveo_failures"] = int(state.get("serveo_failures") or 0) + 1
        state["serveo_next_attempt"] = time.time() + SSH_RETRY_SECONDS
        try:
            process.kill()
        except OSError:
            pass
        return ""
    state["serveo_failures"] = 0
    state["serveo_next_attempt"] = 0.0
    return address


def ssh_address(port: int, state: dict) -> str:
    """Запасной туннель через ssh: поднимаем и возвращаем рабочий адрес.

    Адрес возвращается только если он отвечает — иначе телефон пойдёт в никуда.
    """
    log("Cloudflare не даёт адрес — поднимаю запасной туннель (ssh)")
    process, ssh_log = start_ssh_tunnel(port)
    state["tunnel"] = process
    state["tunnel_kind"] = "ssh"
    state["ssh_log"] = ssh_log
    address = wait_for_ssh_address(process, ssh_log, timeout=90)
    if not address:
        state["ssh_failures"] = int(state.get("ssh_failures") or 0) + 1
        state["ssh_next_attempt"] = time.time() + SSH_RETRY_SECONDS
        return ""
    # Бесплатный тариф замедляет ответы до минуты, поэтому одна неудачная
    # проверка — ещё не смерть туннеля. Пробуем несколько раз и только потом
    # выбрасываем процесс: иначе живой адрес терялся из-за одной задержки.
    works = False
    for attempt in range(1, SSH_CHECK_ATTEMPTS + 1):
        if address_works_via_public_dns(address, timeout=150):
            works = True
            break
        log(f"запасной туннель не ответил (попытка {attempt}/{SSH_CHECK_ATTEMPTS})")
        if attempt < SSH_CHECK_ATTEMPTS:
            time.sleep(SSH_CHECK_WAIT)
    if not works:
        log("запасной туннель не отвечает")
        state["ssh_failures"] = int(state.get("ssh_failures") or 0) + 1
        state["ssh_next_attempt"] = time.time() + SSH_RETRY_SECONDS
        try:
            process.kill()
        except OSError:
            pass
        return ""
    if not page_loads_fully(address, timeout=90):
        # Запасной сервис отдаёт страницу обрывками: телефон покажет
        # «сервер недоступен». Такой адрес не публикуем.
        log("запасной туннель режет страницу — не публикую")
        state["ssh_failures"] = int(state.get("ssh_failures") or 0) + 1
        state["ssh_next_attempt"] = time.time() + SSH_RETRY_SECONDS
        try:
            process.kill()
        except OSError:
            pass
        return ""
    state["ssh_failures"] = 0
    state["ssh_next_attempt"] = 0.0
    return address


def ensure_tunnel(port: int, state: dict) -> None:
    process = state.get("tunnel")
    kind = str(state.get("tunnel_kind") or "cloudflare")
    serveo_failures = int(state.get("serveo_failures") or 0)
    serveo_next = float(state.get("serveo_next_attempt") or 0)
    # Если пауза назначена — ждём её; иначе первые попытки идут подряд.
    serveo_due = (serveo_failures < 3 and not serveo_next) or time.time() >= serveo_next
    if process is not None and process.poll() is None:
        # Туннель жив, но опубликованный адрес может быть не тем, что работает.
        # В опубликованной странице Mini App вшит постоянный адрес serveo:
        # если основным встал другой туннель, serveo надо вернуть — иначе
        # страница открывается, а API не отвечает. Не чаще раза в минуту,
        # чтобы сессии serveo не вытесняли друг друга.
        published = read_url()
        need_serveo = (
            kind != "serveo"
            and "serveousercontent.com" in published
            and time.time() >= float(state.get("serveo_retry_at") or 0)
        )
        if not ((kind == "ssh" and serveo_due) or need_serveo):
            return
        if need_serveo:
            state["serveo_retry_at"] = time.time() + SERVEO_RESTART_PAUSE
        log("туннель на месте, но возвращаю serveo (постоянный адрес Mini App)")
    elif process is not None:
        log(f"туннель упал (код {process.returncode}) — поднимаю заново")
        if kind == "serveo":
            # Сеанс serveo умирает быстро, а новый сеанс с тем же именем
            # вытесняет предыдущий: без паузы край serveo долго отдаёт 502.
            state["serveo_next_attempt"] = time.time() + SERVEO_RESTART_PAUSE
    # Пока сервер не отвечает, туннель бесполезен: адрес всё равно не заработает,
    # а перебор туннелей занимает минуты, за которые супервизор не доходит до
    # перезапуска сервера — и сервер остаётся лежать.
    if not server_health(port, timeout=20):
        log("сервер сбора не отвечает — туннель пока не поднимаю")
        return
    # После неудач ждём: Cloudflare отвечает «429 Too Many Requests» на частые
    # запросы нового адреса, и без паузы туннель не поднимется вовсе.
    failures = int(state.get("tunnel_failures") or 0)
    next_attempt = float(state.get("tunnel_next_attempt") or 0)
    if time.time() < next_attempt:
        return
    address = ""
    kind = str(state.get("tunnel_kind") or "cloudflare")

    # Запасные варианты: ssh-туннель (localhost.run) — для них действует
    # пауза между попытками, чтобы не перебирать мёртвые адреса.
    ssh_failures = int(state.get("ssh_failures") or 0)
    ssh_due = ssh_failures < 3 or time.time() >= float(state.get("ssh_next_attempt") or 0)

    # Ngrok работает вторым каналом (ensure_ngrok_channel), а не основным:
    # как основной он вытеснял processы serveo и забирал его постоянный адрес.

    # Основной вариант — serveo: адрес постоянный, а страница отдаётся целиком
    # за доли секунды. Cloudflare с этого IP отклоняет туннели («Tunnel not
    # found» — исчерпана суточная квота), а бесплатный localhost.run режет
    # поток: страница обрывалась на середине, и телефон показывал «сервер
    # недоступен». Поэтому serveo идёт первым, а остальные — запасными.
    serveo_failures = int(state.get("serveo_failures") or 0)
    serveo_due = serveo_failures < 3 or time.time() >= float(state.get("serveo_next_attempt") or 0)
    if not address and serveo_due:
        address = serveo_address(port, state)
        if address:
            kind = "serveo"

    # Запасной туннель уже работал — Cloudflare для этого адреса новых адресов
    # больше не выдаёт, поэтому сначала поднимаем ssh, а не тратим квоту.
    if not address and (kind == "ssh" or SSH_FIRST) and ssh_due:
        address = ssh_address(port, state)
        if not address:
            kind = "cloudflare"

    if not address and CLOUDFLARE_ENABLED:
        for attempt in range(1, 3):
            for protocol in ("http2", "auto"):
                process = start_tunnel(port, protocol)
                state["tunnel"] = process
                state["tunnel_kind"] = "cloudflare"
                # Cloudflare выдаёт адрес quick-туннеля не сразу: сначала идут
                # проверки связи, и на загруженной машине это занимает больше
                # минуты. Раньше мы ждали 45 секунд и убивали туннель раньше, чем
                # он успевал получить адрес.
                address = wait_for_address(process, timeout=120)
                if address:
                    break
                log(f"туннель не дал адрес ({protocol}, попытка {attempt}/2) — повторяю")
                try:
                    process.kill()
                except OSError:
                    pass
                time.sleep(5)
            if not address:
                continue
            log(f"адрес получен: {address} — проверяю, что он отвечает")
            if address_works(address, timeout=90):
                break
            # Cloudflare поднимает туннель не сразу: адрес появляется раньше, чем
            # соединение с краем вступает в силу. Новый туннель Cloudflare создаёт
            # не чаще раза в минуту и ограничивает их число с одного адреса, поэтому
            # дешёвое решение — подождать тот же адрес, а не создавать новый.
            for _ in range(TUNNEL_EXTRA_CHECKS):
                time.sleep(TUNNEL_EXTRA_WAIT)
                # Пока ждём адрес, сервер сбора всё это время может лежать —
                # поднимаем его здесь, иначе телефон ждёт сервера минутами.
                ensure_server(port, int(state.get("server_limit") or 300), state)
                if address_works(address, timeout=60):
                    break
            else:
                log("адрес не отвечает (Cloudflare не соединился с краем) — пробую другой")
                address = ""
                try:
                    process.kill()
                except OSError:
                    pass
                time.sleep(3)
        if not address and ssh_due:
            # Cloudflare недоступен (429 или 1033) — поднимаем запасной туннель
            # через ssh: он работает на другой инфраструктуре. Если и он не
            # ответил несколько раз подряд, пробуем снова не раньше чем через
            # SSH_RETRY_SECONDS: иначе запасной вариант отключается навсегда.
            address = ssh_address(port, state)
        elif not address:
            log("запасной ssh-туннель не отвечает — жду, пока отпустит лимит Cloudflare")
    elif not address and ssh_due and kind != "ssh":
        # Cloudflare выключен (квота исчерпана) — сразу пробуем запасной туннель.
        address = ssh_address(port, state)
    if not address:
        failures += 1
        pause = TUNNEL_BACKOFF_SECONDS[min(failures, len(TUNNEL_BACKOFF_SECONDS) - 1)]
        state["tunnel_failures"] = failures
        state["tunnel_next_attempt"] = time.time() + pause
        log(f"туннель не поднялся — следующая попытка через {pause} с "
            "(Cloudflare не даёт новые адреса чаще, чем раз в минуту)")
        return
    state["tunnel_failures"] = 0
    state["tunnel_next_attempt"] = 0.0
    state["ssh_failures"] = 0
    if address != read_url():
        apply_address(address)
    else:
        log("адрес туннеля не изменился — кнопка меню остаётся прежней")


def tunnel_stopped_answering(state: dict) -> bool:
    """Живой процесс туннеля, чей адрес перестал отвечать, — перезапускаем.

    Cloudflare может держать процесс на плаву, пока соединение с краем уже
    потеряно: телефон получает 530. Раз в несколько минут проверяем адрес и,
    если он молчит, поднимаем новый туннель.
    """
    tunnel = state.get("tunnel")
    if tunnel is None or tunnel.poll() is not None:
        return False
    kind = str(state.get("tunnel_kind") or "")
    address = read_url()
    if kind == "serveo":
        # Serveo тоже может выдать другой домен: перечитываем адрес из лога.
        fresh = serveo_log_address(state.get("serveo_log"))
        if fresh and fresh != address:
            log(f"serveo сменил адрес туннеля на {fresh}")
            if address_works(fresh, timeout=60):
                apply_address(fresh)
                return False
            address = fresh
    if kind == "ssh":
        # Сервис подставляет случайный домен и меняет его на лету: процесс
        # туннеля жив, а адрес в файле уже не работает. Перечитываем адрес
        # из лога — если сервис выдал новый, публикуем его.
        fresh = ssh_log_address(state.get("ssh_log"))
        if fresh and fresh != address:
            log(f"сервис сменил адрес туннеля на {fresh}")
            if address_works_via_public_dns(fresh, timeout=120):
                apply_address(fresh)
                return False
            address = fresh
    if not address:
        return False
    if kind == "ssh":
        # Адрес запасного туннеля локальный резолвер не отдаёт — проверяем
        # его через публичный DNS, как это сделает телефон.
        works = address_works_via_public_dns(address, timeout=150)
    else:
        works = address_works(address, timeout=90)
    if works and kind == "ssh" and not page_loads_fully(address, timeout=90):
        # Ответ есть, но страница обрывается на середине — телефон всё равно
        # покажет «сервер недоступен». Считаем такой адрес негодным.
        log("адрес отдаёт обрезанную страницу — поднимаю новый")
        works = False
    if works:
        return False
    log("адрес туннеля перестал отвечать — поднимаю новый")
    # Мёртвый адрес убираем из файла: иначе и кнопка бота, и страница на
    # телефоне идут по нему вместо живого.
    try:
        URL_FILE.write_text("", encoding="utf-8")
    except OSError:
        pass
    try:
        tunnel.kill()
    except OSError:
        pass
    state["tunnel"] = None
    return True


# --- основной цикл --------------------------------------------------------

def alive(pid: int) -> bool:
    """Жив ли процесс с таким PID (без psutil, чтобы не тянуть зависимость)."""
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            handle = kernel32.OpenProcess(0x1000, False, int(pid))
            if handle:
                kernel32.CloseHandle(handle)
                return True
            return False
        except (AttributeError, OSError, TypeError, ValueError):
            return False
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError, PermissionError):
        return False


def already_running() -> bool:
    """Не дать запустить второй супервизор: два туннеля спорят за адрес."""
    if not PID_FILE.exists():
        return False
    try:
        pid = int(PID_FILE.read_text(encoding="utf-8").strip() or 0)
    except ValueError:
        return False
    if pid and pid != os.getpid() and alive(pid):
        log(f"супервизор уже запущен (PID {pid}) — второй не нужен")
        return True
    PID_FILE.unlink(missing_ok=True)
    return False


def run(port: int, limit: int, interval: int) -> int:
    DATA.mkdir(parents=True, exist_ok=True)
    if already_running():
        return 0
    PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
    log("супервизор запущен (PID %d), порт %d" % (os.getpid(), port))
    state: dict = {"server": None, "tunnel": None, "server_limit": limit}

    def shutdown(signum, frame):  # noqa: ANN001 - сигнал Windows/POSIX
        log("останавливаю супервизор")
        for name in ("server", "tunnel"):
            process = state.get(name)
            if process is not None and process.poll() is None:
                try:
                    process.terminate()
                except OSError:
                    pass
        for process in list(NGROK_PROCESSES):
            if process.poll() is None:
                try:
                    process.terminate()
                except OSError:
                    pass
        NGROK_PROCESSES.clear()
        PID_FILE.unlink(missing_ok=True)
        sys.exit(0)

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    try:
        next_publish = 0.0
        # Сторожевой таймер: процесс может быть жив, но не отвечать — тогда
        # телефон получает «Failed to fetch». Спрашиваем /api/status и, если
        # сервер молчит три раза подряд уже после льготного периода,
        # перезапускаем его.
        next_health = time.time() + FIRST_HEALTH_DELAY
        next_tunnel_check = time.time() + TUNNEL_CHECK_SECONDS
        next_backup_check = time.time() + 30
        health_failures = 0
        watched_pid = -1
        server_started_at = time.time()
        next_wait_log = 0.0
        while True:
            ensure_server(port, limit, state)
            process = state.get("server")
            current_pid = process.pid if process is not None else 0
            if current_pid != watched_pid:
                # Сервер только что (пере)запущен — даём ему время подняться:
                # на загруженной машине старт занимает минуты, и это не зависание.
                watched_pid = current_pid
                health_failures = 0
                server_started_at = time.time()
                next_health = time.time() + FIRST_HEALTH_DELAY

            verified = False
            if time.time() >= next_health:
                next_health = time.time() + max(interval, HEALTH_INTERVAL)
                verified = server_health(port, timeout=HEALTH_TIMEOUT)
                if verified:
                    health_failures = 0
                elif time.time() - server_started_at < SERVER_GRACE_SECONDS:
                    # Сервер ещё поднимается — не считаем это зависанием и не
                    # трогаем его.
                    if time.time() >= next_wait_log:
                        log("сервер сбора ещё не отвечает — жду")
                        next_wait_log = time.time() + 60
                else:
                    health_failures += 1
                    log(f"сервер сбора не отвечает ({health_failures}/{HEALTH_FAILURES_LIMIT})")
                    if health_failures >= HEALTH_FAILURES_LIMIT:
                        if process is None:
                            log("сервер запущен сторонне — перезапустить его не могу")
                        else:
                            log("сервер сбора завис — перезапускаю")
                            try:
                                process.kill()
                            except OSError:
                                pass
                        health_failures = 0
                        next_health = time.time() + FIRST_HEALTH_DELAY

            # Туннель поднимаем и проверяем только когда сервер отвечает: иначе
            # мы бы забраковали исправный адрес только потому, что сервер ещё
            # поднимается, и перебирали бы туннели по кругу. Живой туннель при
            # этом не трогаем. Сторожевой таймер спрашивает сервер жёстко (20 с),
            # а перед проверкой туннеля — терпеливо (60 с): на загруженной
            # машине ответ приходит дольше, и иначе сломанный туннель остался бы
            # без проверки.
            tunnel = state.get("tunnel")
            tunnel_alive = tunnel is not None and tunnel.poll() is None
            if tunnel_alive and time.time() >= next_tunnel_check:
                # Запасной туннель проверяем чаще: сервис подставляет случайный
                # домен и меняет его на лету, поэтому проверка раз в пять минут
                # оставляла телефон на мёртвом адресе.
                kind = str(state.get("tunnel_kind") or "")
                # Запасной туннель и serveo проверяем часто: сервис подставляет
                # случайный домен и меняет его на лету, а serveo вообще рвёт
                # анонимную сессию через 10 минут. Проверка раз в пять минут
                # оставляла телефон на мёртвом адресе.
                wait = SSH_CHECK_INTERVAL if kind in ("ssh", "serveo") else TUNNEL_CHECK_SECONDS
                next_tunnel_check = time.time() + wait
                if server_health(port, timeout=60) and tunnel_stopped_answering(state):
                    tunnel_alive = False
            if verified or tunnel_alive:
                ensure_tunnel(port, state)
            elif time.time() >= next_wait_log:
                next_wait_log = time.time() + 60
                if server_health(port, timeout=60):
                    # Сервер жив, просто медленный — туннель поднимать можно.
                    ensure_tunnel(port, state)
                else:
                    log("сервер сбора ещё не отвечает — туннель подождёт")

            # Запасной туннель держим постоянно: он перекрывает десятиминутный
            # срок жизни анонимной сессии serveo, и телефон всегда найдёт живой
            # адрес, даже если основной только что умер.
            if SERVE_BACKUP and time.time() >= next_backup_check:
                next_backup_check = time.time() + 45
                if server_health(port, timeout=30):
                    ensure_backup_tunnel(port, state)

            # Второй канал (ngrok) живёт рядом с serveo: пока основной адрес
            # цел, он просто держит запасной путь к серверу.
            ensure_ngrok_channel(port, state)

            # Сообщения в канале живут 12 часов — перепубликовываем адрес,
            # чтобы страница на телефоне всегда находила живой сервер.
            if time.time() >= next_publish:
                address = read_url()
                if address and address_alive(address, timeout=25):
                    publish_address(address)
                elif address:
                    # Адрес в файле погас (туннель перезапустился) — ждём, пока
                    # супервизор поднимет новый, и не публикуем мёртвый.
                    log("адрес в файле не отвечает — перепубликацию пропускаю")
                backup_address = str((state.get("backup") or {}).get("address") or "")
                if backup_address and backup_address != address:
                    publish_address(backup_address)
                ngrok_url = str(state.get("ngrok_url") or "")
                if ngrok_url and ngrok_url not in (address, backup_address):
                    publish_address(ngrok_url)
                next_publish = time.time() + 1800
            # Сервер поднимаем ещё раз после работы с туннелем: пока он лежал,
            # супервизор мог уйти в перебор туннелей и пропустить перезапуск.
            ensure_server(port, limit, state)
            time.sleep(interval)
    except KeyboardInterrupt:
        shutdown(None, None)
    finally:
        PID_FILE.unlink(missing_ok=True)
    return 0


def status() -> int:
    info = {
        "supervisor_pid": PID_FILE.read_text(encoding="utf-8").strip() if PID_FILE.exists() else "",
        "port_busy": port_busy(8899),
        "tunnel_url": read_url(),
        "ngrok_url": (
            NGROK_URL_FILE.read_text(encoding="utf-8").strip()
            if NGROK_URL_FILE.exists()
            else ""
        ),
        "menu_button": "",
    }
    try:
        result = subprocess.run(
            [PYTHON, str(ROOT / "scripts" / "bot_menu.py")],
            capture_output=True, text=True, cwd=str(ROOT), timeout=60,
        )
        info["menu_button"] = (result.stdout or "").strip()
    except (OSError, subprocess.SubprocessError):
        pass
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


def stop() -> int:
    if not PID_FILE.exists():
        print("супервизор не запущен")
        return 0
    pid = int(PID_FILE.read_text(encoding="utf-8").strip() or 0)
    subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                   capture_output=True, text=True, timeout=60)
    PID_FILE.unlink(missing_ok=True)
    print(f"супервизор {pid} остановлен")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Супервизор сервера сбора")
    parser.add_argument("--port", type=int, default=8899)
    parser.add_argument("--limit", type=int, default=300, help="контактов за запуск парсинга")
    parser.add_argument("--interval", type=int, default=15, help="пауза между проверками, с")
    parser.add_argument("--status", action="store_true", help="показать состояние")
    parser.add_argument("--stop", action="store_true", help="остановить супервизор")
    args = parser.parse_args()

    if args.status:
        return status()
    if args.stop:
        return stop()
    return run(args.port, args.limit, args.interval)


if __name__ == "__main__":
    raise SystemExit(main())
