"""Картинка 640x360 для Mini App (обложка в BotFather).

Генерирует простой градиент с подписью — Pillow, без внешних ресурсов.
"""

from __future__ import annotations

import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "miniapp_logo.png"


def font(size: int):
    for name in ("segoeuib.ttf", "arialbd.ttf", "DejaVuSans-Bold.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def main() -> int:
    width, height = 640, 360
    image = Image.new("RGB", (width, height), (23, 33, 43))
    draw = ImageDraw.Draw(image)

    # Вертикальный градиент фирменного цвета.
    for y in range(height):
        ratio = y / height
        color = (
            int(0x2C + (0x40 - 0x2C) * ratio),
            int(0x7F + (0xA7 - 0x7F) * ratio),
            int(0xB8 + (0xE3 - 0xB8) * ratio),
        )
        draw.line([(0, y), (width, y)], fill=color)

    # Круг-логотип слева.
    draw.ellipse([48, 108, 168, 228], fill=(255, 255, 255))
    draw.ellipse([86, 146, 130, 190], fill=(44, 127, 184))

    draw.text((200, 132), "TG&VK Parser", fill=(255, 255, 255), font=font(52))
    draw.text((202, 200), "Контакты из Telegram и VK", fill=(232, 244, 255), font=font(26))

    OUT.parent.mkdir(parents=True, exist_ok=True)
    image.save(OUT, "PNG")
    print(f"Готово: {OUT} ({OUT.stat().st_size} байт), {width}x{height}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
