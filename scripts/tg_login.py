"""Authorises a Telethon (MTProto) session for the user's Telegram account.

Two ways in:
  1) password  — the account has 2FA, Telegram accepts the SRP password directly
                 (the same trick my.telegram.org uses), no login code needed;
  2) code      — the login code is read from the Telegram Desktop service chat
                 through UI Automation (scripts/tg_last_code.ps1) or from
                 data/tg_login_code.txt.

Secrets are never printed.

Usage:  python scripts/tg_login.py
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from contact_harvester.config import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

API_ID = os.environ.get("CH_TELEGRAM_API_ID", "")
API_HASH = os.environ.get("CH_TELEGRAM_API_HASH", "")
PHONE = os.environ.get("CH_TELEGRAM_PHONE", "")
PASSWORD = os.environ.get("CH_TELEGRAM_PASSWORD", "")
SESSION = ROOT / "data" / "tg_user"

CODE_SCRIPT = ROOT / "scripts" / "tg_last_code.ps1"
CODE_FILE = ROOT / "data" / "tg_login_code.txt"


def read_last_code() -> str:
    """Return the newest login code currently visible in Telegram Desktop."""
    proc = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(CODE_SCRIPT),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    match = re.search(r"CODE=(\d{4,6})", proc.stdout or "")
    return match.group(1) if match else ""


def read_code_file() -> str:
    """Code typed into data/tg_login_code.txt (fallback when UI reading fails)."""
    if not CODE_FILE.is_file():
        return ""
    match = re.search(r"\d{4,6}", CODE_FILE.read_text(encoding="utf-8", errors="replace"))
    return match.group(0) if match else ""


def wait_new_code(baseline: str, timeout: int = 900) -> str:
    """Wait until a login code different from `baseline` shows up."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        code = read_code_file()
        if code and code != baseline:
            return code
        code = read_last_code()
        if code and code != baseline:
            return code
        time.sleep(3)
    raise RuntimeError("Код входа не появился в приложении Telegram за отведённое время")


async def login(client: object, force_sms: bool = False) -> str:
    """Authorise the client, preferring the 2FA password over the login code."""
    from telethon import errors, password as pwd_mod  # type: ignore import-not-found
    from telethon.tl import functions, types  # type: ignore import-not-found

    await client.connect()
    if await client.is_user_authorized():
        return "сессия уже авторизована"

    baseline = read_last_code()
    print(f"Базовый код в приложении: {baseline or 'нет'}")

    # Регистрируем phone_code_hash на стороне Telegram.
    sent = await client.send_code_request(PHONE)
    print(f"Код входа запрошен у Telegram (тип: {type(sent.type).__name__}).")

    if force_sms:
        # Telegram отвечает SendCodeUnavailableError, когда для этого номера
        # исчерпан текущий способ доставки; тогда нужен следующий resend.
        for reason in ("sms", "sms", "call", "app"):
            try:
                await client(
                    functions.auth.ResendCodeRequest(PHONE, sent.phone_code_hash, reason)
                )
                print(f"Код запрошен заново способом «{reason}» на номер из CH_TELEGRAM_PHONE.")
                break
            except errors.SendCodeUnavailableError:
                print(f"Способ «{reason}» недоступен, пробую следующий.")
            except Exception as exc:  # noqa: BLE001
                print(f"Не удалось запросить «{reason}»: {type(exc).__name__}: {exc}")

    if PASSWORD:
        try:
            pwd = await client(functions.account.GetPasswordRequest())
            check = pwd_mod.compute_check(pwd, PASSWORD)
            result = await client(
                functions.auth.SignInRequest(PHONE, sent.phone_code_hash, check)
            )
            await client._on_login(result.user)  # type: ignore[attr-defined]
            return "вход выполнен по SRP-паролю 2FA (без кода)"
        except errors.AuthKeyUnregisteredError:
            print("Ключ не зарегистрирован — нужен код входа.")
        except errors.SessionPasswordNeededError:
            print("Сервер ожидает код входа.")
        except Exception as exc:  # noqa: BLE001
            print(f"SRP-вход не удался: {type(exc).__name__}: {exc}")

    code = wait_new_code(baseline)
    print(f"Получен код входа ({len(code)} цифр)")
    await client.sign_in(code=code)
    return "вход выполнен по коду из приложения"


def main() -> int:
    if not (API_ID and API_HASH and PHONE):
        print("Нужны CH_TELEGRAM_API_ID, CH_TELEGRAM_API_HASH и CH_TELEGRAM_PHONE в .env")
        return 1

    force_sms = "--sms" in sys.argv

    from telethon import TelegramClient  # type: ignore import-not-found

    SESSION.parent.mkdir(parents=True, exist_ok=True)
    client = TelegramClient(
        str(SESSION) + ".session",
        int(API_ID),
        API_HASH,
    )

    result = client.loop.run_until_complete(login(client, force_sms=force_sms))
    print(result)

    me = client.loop.run_until_complete(client.get_me())
    print(f"Авторизация успешна: {me.first_name or ''} {me.last_name or ''} (id {me.id})")
    client.disconnect()
    return 0


if __name__ == "__main__":
    sys.exit(main())
