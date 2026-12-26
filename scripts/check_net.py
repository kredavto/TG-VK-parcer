"""Проверка сетевого окружения для доступа с телефона."""
from __future__ import annotations

import socket
import subprocess
import sys


def local_ip_probe() -> str:
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("8.8.8.8", 80))
        return probe.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        probe.close()


def main() -> int:
    print("local_ip (UDP-проба):", local_ip_probe())
    print("hostname:", socket.gethostname())
    try:
        out = subprocess.run(
            ["ipconfig"], capture_output=True, text=True, encoding="utf-8", errors="replace"
        ).stdout
        for line in out.splitlines():
            if "IPv4" in line:
                print("ipconfig:", line.strip())
    except OSError as exc:
        print("ipconfig недоступен:", exc)

    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "(New-Object Security.Principal.WindowsPrincipal "
             "[Security.Principal.WindowsIdentity]::GetCurrent())"
             ".IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)"],
            capture_output=True, text=True, encoding="utf-8", errors="replace"
        ).stdout.strip()
        print("elevated:", out)
    except OSError as exc:
        print("проверка прав не удалась:", exc)
    return 0


if __name__ == "__main__":
    sys.exit(main())
