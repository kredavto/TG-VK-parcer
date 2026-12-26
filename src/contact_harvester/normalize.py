"""Нормализация контактов: телефоны, почта, ники, ссылки."""

from __future__ import annotations

import re
from urllib.parse import urlsplit, urlunsplit

import phonenumbers
from phonenumbers import NumberParseException, PhoneNumberFormat, region_code_for_number

_PHONE_STRIP = re.compile(r"[^\d+]")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,24}")
_TG_USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{4,32}$")
_VK_USERNAME_RE = re.compile(r"^[A-Za-z0-9_\.]{3,32}$")


def normalize_phone(raw: str, default_region: str = "RU") -> tuple[str, str] | None:
    """Нормализует номер в E.164. Возвращает (e164, human_readable) либо None."""
    cleaned = _PHONE_STRIP.sub("", raw.strip())
    if not cleaned or cleaned.count("+") > 1:
        return None
    if cleaned.startswith("+"):
        cleaned = "+" + cleaned[1:]
    elif cleaned.startswith("00"):
        cleaned = "+" + cleaned[2:]

    region = default_region.upper() if default_region else None
    try:
        parsed = phonenumbers.parse(cleaned, region)
    except NumberParseException:
        return None

    if not phonenumbers.is_possible_number(parsed):
        # 8XXXXXXXXXX — российский формат, приводим к +7
        digits = cleaned.lstrip("+")
        if len(digits) == 11 and digits.startswith("8"):
            try:
                parsed = phonenumbers.parse("+7" + digits[1:], region)
            except NumberParseException:
                return None
        if not phonenumbers.is_possible_number(parsed):
            return None

    e164 = phonenumbers.format_number(parsed, PhoneNumberFormat.E164)
    pretty = phonenumbers.format_number(parsed, PhoneNumberFormat.INTERNATIONAL)
    return e164, pretty


def is_valid_email(value: str) -> bool:
    match = _EMAIL_RE.fullmatch(value)
    if not match:
        return False
    local, _, domain = value.partition("@")
    if len(local) > 64 or ".." in local or local.startswith(".") or local.endswith("."):
        return False
    if ".." in domain or domain.startswith(".") or domain.endswith("."):
        return False
    tld = domain.rsplit(".", 1)[-1].lower()
    if len(tld) < 2 or tld.isdigit():
        return False
    return True


def normalize_email(value: str) -> str:
    return value.strip().strip(".,;:!?").lower()


def normalize_telegram(value: str) -> str:
    """Нормализует @username / t.me/username / https://t.me/username."""
    raw = value.strip().lower()
    raw = re.sub(r"^(?:https?://)?(?:www\.)?(?:t|telegram)\.(?:me|com)/", "", raw)
    raw = raw.lstrip("@")
    raw = raw.split("?")[0].split("/")[0]
    if raw in {"joinchat", "s", "share", "proxy", "iv"}:
        return ""
    if not _TG_USERNAME_RE.match(raw):
        return ""
    return raw


def normalize_vk(value: str) -> str:
    """Нормализует ссылку/ники VK: vk.com/x, vk.ru/x, m.vk.com/x, id123."""
    raw = value.strip().lower()
    raw = re.sub(r"^(?:https?://)?(?:www\.|m\.)?(?:vk\.com|vk\.ru)/", "", raw)
    raw = raw.lstrip("@").split("?")[0].split("/")[0]
    if raw.startswith(("club", "public", "event", "group")) and raw[4:].isdigit():
        return raw
    if raw.startswith("id") and raw[2:].isdigit():
        return raw
    if raw.startswith("public"):
        return raw
    if not _VK_USERNAME_RE.match(raw):
        return ""
    return raw


def normalize_url(value: str) -> str:
    raw = value.strip()
    if not raw:
        return ""
    if raw.startswith("//"):
        raw = "https:" + raw
    if not re.match(r"^https?://", raw, re.I):
        raw = "https://" + raw
    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    netloc = parts.netloc.lower()
    path = parts.path.rstrip("/")
    return urlunsplit((scheme, netloc, path, parts.query, ""))


def region_of(e164: str) -> str:
    """Код региона E.164-номера (например '+7' -> 'RU')."""
    try:
        parsed = phonenumbers.parse(e164, None)
    except NumberParseException:
        return ""
    return region_code_for_number(parsed) or ""
