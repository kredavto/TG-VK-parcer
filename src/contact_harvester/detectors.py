"""Детекторы контактов: телефоны, почта, мессенджеры, ссылки."""

from __future__ import annotations

import re

# --- Телефоны -------------------------------------------------------------
# Основные паттерны: с кодом страны, с разделителями, «голые» 10-11 цифр.
_PHONE_PATTERNS = [
    re.compile(r"(?<![\w+])\+\d[\d\s\-().]{7,18}\d(?![\w])"),
    re.compile(r"(?<![\w+])8[\s\-]?\(?\d{3}\)?[\s\-]?\d{3}[\s\-]?\d{2}[\s\-]?\d{2}(?![\w])"),
    re.compile(r"(?<![\w+])\(?\d{3}\)?[\s\-]?\d{3}[\s\-]?\d{2}[\s\-]?\d{2}(?![\w])"),
    re.compile(r"(?<![\w+])\d{3}[\s\-]\d{3}[\s\-]\d{4}(?![\w])"),
]

# Числа, которые похожи на телефоны, но обычно им не являются.
_PHONE_FALSE_POSITIVE = re.compile(
    r"(?:^|\D)(?:"
    r"\d{1,2}[./]\d{1,2}[./]\d{2,4}"     # даты
    r"|\d{1,2}:\d{2}(?::\d{2})?"         # время
    r"|\d{4}[-/]\d{4}"                  # год-номер
    r"|\d+\s*(?:%|руб|р\.|коп|₽|usd|eur|\$)"  # цены
    r"|(?:№|N|Nº)\s*\d+"                # номера заказов
    r")",
    re.IGNORECASE,
)

# Контекстные маркеры, усиливающие уверенность.
_PHONE_CONTEXT = re.compile(
    r"(?:тел(?:ефон|ф)?|моб(?:ильн(?:ый|ая)?)?|звон(?:ите|ок|ить)|"
    r"whatsapp|wa|viber|telegram|телега|вотсап|вiber|phone|mobile|call|"
    r"напишите|напиши|пишите|пиши|контакт(?:ы|и)?|связ(?:ь|итесь))",
    re.IGNORECASE,
)

# --- Почта ----------------------------------------------------------------
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,24}")
_EMAIL_OBFUSCATED = re.compile(r"\b[\w.\-]+\s*(?:\[?\(?at\)?\]?|&#64;|@)\s*[\w.\-]+\s*(?:\[?\(?dot\)?\]?|\.)\s*[A-Za-z]{2,12}\b", re.I)

# --- Мессенджеры и ссылки ------------------------------------------------
_TG_LINK = re.compile(r"(?:https?://)?(?:www\.)?(?:t|telegram)\.(?:me|com)/([A-Za-z0-9_+]{4,32})", re.I)
_TG_HANDLE = re.compile(r"(?<![\w@/])@([A-Za-z][A-Za-z0-9_]{3,31})\b")
#: Telegram ID человека без публичного ника — метка вида «tg:123456789».
_TG_ID = re.compile(r"(?<![\w])tg:\s*(\d{1,12})(?![\w])")
_VK_LINK = re.compile(r"(?:https?://)?(?:www\.|m\.)?(?:vk\.com|vk\.ru)/([A-Za-z0-9_\.]{3,32})", re.I)
_VK_ID = re.compile(r"(?<![\w/])(?:id|club|public|event)(\d{1,12})\b", re.I)
_WA_LINK = re.compile(r"(?:https?://)?(?:www\.)?wa\.me/?(\d{7,15})\b", re.I)
_WA_API_LINK = re.compile(r"(?:https?://)?(?:api\.whatsapp\.com/send\?phone=)(\d{7,15})", re.I)
_VIBER_LINK = re.compile(
    r"(?:https?://)?(?:chat\.viber\.com|viber\.com/chat)(?:/)?(?:\?number=|\+)?(\d{7,15})", re.I
)
_URL_RE = re.compile(
    r"https?://(?:www\.)?[-a-zA-Z0-9@:%._\+~#=]{2,256}\.[a-zA-Z]{2,24}\b(?:[-a-zA-Z0-9@:%_\+.~#?&/=]*)"
)
_MESSENGER_DOMAINS = {
    "wa.me": "whatsapp",
    "api.whatsapp.com": "whatsapp",
    "chat.viber.com": "viber",
    "viber.com": "viber",
    "t.me": "telegram",
    "telegram.me": "telegram",
    "vk.com": "vk",
    "vk.ru": "vk",
    "instagram.com": "instagram",
    "ok.ru": "odnoklassniki",
    "facebook.com": "facebook",
    "youtube.com": "youtube",
    "youtu.be": "youtube",
    "twitter.com": "twitter",
    "x.com": "twitter",
    "linkedin.com": "linkedin",
    "tiktok.com": "tiktok",
    "discord.gg": "discord",
    "discord.com": "discord",
    "signal.me": "signal",
}

# Слова, рядом с которыми телефон почти наверняка настоящий.
_STRONG_PHONE_MARKERS = re.compile(
    r"(?:тел(?:ефон|ф|ия|ию)?\s*[:\-–]?|тел\.?\s*[:\-–]?\s*|"
    r"моб(?:ильн(?:ый|ая|ого)?)?\s*[:\-–]?|"
    r"whatsapp\s*[:\-–]?|вотсап\s*[:\-–]?|viber\s*[:\-–]?|"
    r"звон(?:ите|ок|ить)\s*[:\-–]?|пишите\s*[:\-–]?|напишите\s*[:\-–]?)",
    re.IGNORECASE,
)

# Числовые ID, которые часто встречаются в трек-номерах заказов.
_ORDER_CONTEXT = re.compile(
    r"(?:заказ(?:а|ом)?\s*№|трек(?:и|-\s*номер)?|tracking|order\s*#|invoice\s*#|bill\s*#|"
    r"сч[её]т\s*№|договор\s*№|№\s*\d)",
    re.IGNORECASE,
)

# Числовые идентификаторы внутри ссылок Telegram — это не телефоны:
#   https://t.me/c/1839638859/27501   — ID приватного чата
#   https://t.me/Bot?start=2127162558  — реферальный код бота
#   https://t.me/Bot?startgroup=12345  — код группы для добавления бота
_TELEGRAM_ID_URL = re.compile(
    r"(?:https?://)?(?:www\.)?(?:t|telegram)\.(?:me|com)/c/(\d{5,})"
    r"|[?&](?:start|startgroup|startapp|startref|ref)=(\d{5,})",
    re.IGNORECASE,
)


def _looks_like_phone_context(text: str, start: int) -> tuple[bool, bool]:
    """Возвращает (сильный_контекст, есть_контекст) для совпадения на позиции start."""
    window = text[max(0, start - 60): start + 60]
    strong = bool(_STRONG_PHONE_MARKERS.search(window))
    generic = bool(_PHONE_CONTEXT.search(window))
    return strong, generic


def _telegram_id_spans(text: str) -> list[tuple[int, int]]:
    """Позиции числовых ID внутри ссылок Telegram (их нельзя считать телефонами)."""
    spans: list[tuple[int, int]] = []
    for match in _TELEGRAM_ID_URL.finditer(text):
        group = 1 if match.group(1) else 2
        spans.append(match.span(group))
    return spans


def extract_phones(text: str, default_region: str = "RU") -> list[tuple[str, int, int, float]]:
    """Ищет телефоны. Возвращает список (исходное_значение, начало, конец, вес_контекста)."""
    results: list[tuple[str, int, int, float]] = []
    seen_spans: list[tuple[int, int]] = []
    id_spans = _telegram_id_spans(text)

    for pattern in _PHONE_PATTERNS:
        for match in pattern.finditer(text):
            span = match.span()
            raw = match.group(0).strip()
            if not raw:
                continue
            # Пропускаем пересечения с уже найденными совпадениями
            if any(span[0] < end and start < span[1] for start, end in seen_spans):
                continue

            digits = re.sub(r"\D", "", raw)
            if len(digits) < 10 or len(digits) > 15:
                continue
            if len(set(digits)) == 1:
                continue
            # Число внутри ссылки Telegram (ID чата или код бота) — не телефон.
            if any(id_start < span[1] and span[0] < id_end for id_start, id_end in id_spans):
                continue
            # Контекст вокруг совпадения: исключаем даты, цены, номера заказов
            context = text[max(0, span[0] - 40): span[1] + 40]
            if _PHONE_FALSE_POSITIVE.search(context) and not _STRONG_PHONE_MARKERS.search(context):
                continue
            if _ORDER_CONTEXT.search(context) and not _STRONG_PHONE_MARKERS.search(context):
                continue

            strong, generic = _looks_like_phone_context(text, span[0])
            weight = 1.0 if strong else (0.6 if generic else 0.35)
            results.append((raw, span[0], span[1], weight))
            seen_spans.append(span)

    results.sort(key=lambda item: item[1])
    return results


def extract_emails(text: str) -> list[tuple[str, int, int]]:
    """Ищет адреса почты, включая обфусцированные вида 'name (at) domain (dot) com'."""
    results: list[tuple[str, int, int]] = []
    seen_spans: list[tuple[int, int]] = []

    for match in _EMAIL_RE.finditer(text):
        raw = match.group(0).strip(".,;:!?()[]<>")
        if not raw:
            continue
        span = match.span()
        results.append((raw, span[0], span[1]))
        seen_spans.append(span)

    for match in _EMAIL_OBFUSCATED.finditer(text):
        span = match.span()
        if any(span[0] < end and start < span[1] for start, end in seen_spans):
            continue
        raw = match.group(0)
        # Сначала раскрываем маркеры, и только затем убираем скобки —
        # иначе (at) превратится в at и заменить его уже не получится.
        raw = re.sub(r"\(\s*at\s*\)|\[\s*at\s*\]|\{\s*at\s*\}|&#64;|\s+at\s+", "@", raw, flags=re.I)
        raw = re.sub(r"\(\s*dot\s*\)|\[\s*dot\s*\]|\{\s*dot\s*\}|\s+dot\s+", ".", raw, flags=re.I)
        raw = re.sub(r"[\s\[\]\(\)\{\}]", "", raw)
        if "." not in raw or "@" not in raw:
            continue
        results.append((raw, span[0], span[1]))
        seen_spans.append(span)

    results.sort(key=lambda item: item[1])
    return results


def extract_telegram(text: str) -> list[tuple[str, int, int, bool]]:
    """Ищет Telegram-ссылки и @ники. Флаг — является ли находка ссылкой."""
    results: list[tuple[str, int, int, bool]] = []
    spans: list[tuple[int, int]] = []

    for match in _TG_LINK.finditer(text):
        raw = match.group(0)
        results.append((raw, match.start(), match.end(), True))
        spans.append(match.span())

    for match in _TG_HANDLE.finditer(text):
        span = match.span()
        if any(span[0] < end and start < span[1] for start, end in spans):
            continue
        results.append((f"@{match.group(1)}", span[0], span[1], False))
        spans.append(span)

    results.sort(key=lambda item: item[1])
    return results


def extract_telegram_ids(text: str) -> list[tuple[str, int, int]]:
    """Ищет Telegram ID людей без публичного ника — метки вида «tg:123456789»."""
    results: list[tuple[str, int, int]] = []
    for match in _TG_ID.finditer(text):
        results.append((match.group(0), match.start(), match.end()))
    results.sort(key=lambda item: item[1])
    return results


def extract_vk(text: str) -> list[tuple[str, int, int]]:
    """Ищет ссылки и идентификаторы VK."""
    results: list[tuple[str, int, int]] = []
    spans: list[tuple[int, int]] = []

    for match in _VK_LINK.finditer(text):
        raw = match.group(0)
        results.append((raw, match.start(), match.end()))
        spans.append(match.span())

    for match in _VK_ID.finditer(text):
        span = match.span()
        if any(span[0] < end and start < span[1] for start, end in spans):
            continue
        results.append((match.group(0), span[0], span[1]))
        spans.append(span)

    results.sort(key=lambda item: item[1])
    return results


def extract_messengers(text: str) -> list[tuple[str, int, int, str]]:
    """Ищет контакты в других мессенджерах (WhatsApp, Viber и т.п.)."""
    results: list[tuple[str, int, int, str]] = []

    for match in _WA_LINK.finditer(text):
        results.append((f"whatsapp:{match.group(1)}", match.start(), match.end(), "whatsapp"))
    for match in _WA_API_LINK.finditer(text):
        results.append((f"whatsapp:{match.group(1)}", match.start(), match.end(), "whatsapp"))
    for match in _VIBER_LINK.finditer(text):
        results.append((f"viber:{match.group(1)}", match.start(), match.end(), "viber"))

    for match in _URL_RE.finditer(text):
        url = match.group(0)
        domain = re.sub(r"^https?://(?:www\.)?", "", url).split("/")[0].lower()
        if domain in _MESSENGER_DOMAINS and domain not in {"t.me", "telegram.me", "vk.com", "vk.ru"}:
            results.append((url, match.start(), match.end(), _MESSENGER_DOMAINS[domain]))

    results.sort(key=lambda item: item[1])
    return results


def extract_websites(text: str) -> list[tuple[str, int, int]]:
    """Ищет обычные сайты, исключая тематические домены."""
    results: list[tuple[str, int, int]] = []
    for match in _URL_RE.finditer(text):
        url = match.group(0)
        domain = re.sub(r"^https?://(?:www\.)?", "", url).split("/")[0].lower()
        if domain in _MESSENGER_DOMAINS:
            continue
        results.append((url, match.start(), match.end()))
    return results
