"""Проверка архива: распаковка и прогон тестов из распакованной копии."""

from __future__ import annotations

import os
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ZIP = ROOT / "contact-harvester.zip"
VERIFY = ROOT / "_verify"


def main() -> int:
    VERIFY.mkdir(exist_ok=True)
    with zipfile.ZipFile(ZIP) as zf:
        zf.extractall(VERIFY)
    pkg = VERIFY / "contact-harvester"
    print("распаковано в:", pkg)

    env = dict(os.environ)
    env["PYTHONPATH"] = str(pkg / "src")
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "tests", "-q", "-m", "not live"],
        cwd=pkg,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    print(proc.stdout[-2500:])
    if proc.stderr.strip():
        print("stderr:", proc.stderr[-1500:])
    print("код возврата:", proc.returncode)

    # Убеждаемся, что в архиве нет секретов и рабочих данных.
    secrets = _env_values()
    with zipfile.ZipFile(ZIP) as zf:
        names = zf.namelist()
        forbidden = [
            n for n in names
            if n.endswith(".env")
            or n.endswith((".db", ".session", ".session-journal"))
            or "/data/" in n
            or n.startswith("contact-harvester/data/")
        ]
        leaked: list[str] = []
        for name in names:
            if not name.endswith((".py", ".md", ".txt", ".example", ".toml", ".ps1", ".cfg", ".ini", ".html")):
                continue
            try:
                blob = zf.read(name).decode("utf-8", errors="ignore")
            except KeyError:
                continue
            for label, value in secrets.items():
                if value and value in blob:
                    leaked.append(f"{name}: {label}")

    print("рабочих файлов в архиве:", forbidden or "нет")
    print("утечек секретов:", leaked or "нет")
    if forbidden or leaked:
        return 1
    return proc.returncode


def _env_values() -> dict[str, str]:
    """Значения секретов из .env (если файл есть) для проверки утечек.

    Проверяются только по-настоящему закрытые значения: токены, хеш API,
    пароль 2FA и номер телефона. Пути и @username бота — не секреты.
    """
    env_path = ROOT / ".env"
    if not env_path.is_file():
        return {}
    sensitive = {
        "CH_VK_ACCESS_TOKEN",
        "CH_TELEGRAM_BOT_TOKEN",
        "CH_TELEGRAM_API_HASH",
        "CH_TELEGRAM_API_ID",
        "CH_TELEGRAM_PASSWORD",
        "CH_TELEGRAM_PHONE",
    }
    values: dict[str, str] = {}
    for line in env_path.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key in sensitive and len(value) >= 8:
            values[key] = value
    # Ключ шифрования Mini App лежит отдельным файлом — тоже не должен утекать.
    miniapp_key = ROOT / "data" / "miniapp_key.txt"
    if miniapp_key.is_file():
        key_value = miniapp_key.read_text(encoding="utf-8", errors="ignore").strip()
        if len(key_value) >= 8:
            values["CH_MINIAPP_KEY"] = key_value
    return values


if __name__ == "__main__":
    raise SystemExit(main())
