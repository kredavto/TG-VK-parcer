"""Движок извлечения: превращает сырой текст в структурированные контакты."""

from __future__ import annotations

import re

from . import detectors, normalize
from .models import (
    EMAIL,
    OTHER_MESSENGER,
    PHONE,
    TELEGRAM,
    TELEGRAM_ID,
    USERNAME,
    VK,
    WEBSITE,
    Contact,
)

# Базовые веса уверенности по типу контакта.
BASE_SCORE = {
    PHONE: 0.55,
    EMAIL: 0.55,
    TELEGRAM: 0.45,
    TELEGRAM_ID: 0.40,
    VK: 0.40,
    OTHER_MESSENGER: 0.35,
    WEBSITE: 0.25,
    USERNAME: 0.30,
}

# Контекстные подсказки рядом с контактом.
_CONTEXT_MARKERS = {
    PHONE: re.compile(
        r"(?:тел(?:ефон|ф)?|моб(?:ил|ильн\w*)?|звон\w+|пиши\w+|напиши\w+|"
        r"whatsapp|вотсап|viber|телеграм|telegram|контакт\w*|связ\w+)",
        re.IGNORECASE,
    ),
    EMAIL: re.compile(
        r"(?:почт\w*|e-?mail|mail|пиши\w+|напиши\w+|контакт\w*|отправ\w+)",
        re.IGNORECASE,
    ),
    TELEGRAM: re.compile(
        r"(?:телеграм|telegram|тг|пиши\w+|напиши\w+|заходи\w+|подпис\w+|ник)",
        re.IGNORECASE,
    ),
    VK: re.compile(
        r"(?:вк|vk|вконтакте|сообществ\w+|группа|подпис\w+|ник)",
        re.IGNORECASE,
    ),
}

# Базовый URL сайта, который заведомо не является контактом конкретного человека.
_GENERIC_SITES = re.compile(
    r"^(?:https?://)?(?:www\.)?(?:"
    r"vk\.com|vk\.ru|t\.me|telegram\.me|wa\.me|chat\.viber\.com|"
    r"instagram\.com|facebook\.com|ok\.ru|youtube\.com|twitter\.com|x\.com|"
    r"linkedin\.com|tiktok\.com|discord\.gg|signal\.me|"
    r"google\.com|youtube\.com|youtu\.be|rutube\.ru|"
    r"t\.ru|k\.ru|dzen\.ru|habr\.com|github\.com"
    r")/?$",
    re.IGNORECASE,
)

# Вероятные имена рядом с контактом (для обогащения карточки).
# Имя принимается только если рядом стоит число, похожее на телефон, —
# иначе «улица Карасу 35» превращается в имя «Карасу».
_PHONE_LIKE = (
    r"(?:\+\s?\d[\d\s\-().]{7,}\d"
    r"|8[\s\-]?\(?\d{3}\)?[\s\-]?\d{3}[\s\-]?\d{2}[\s\-]?\d{2}"
    r"|\(?\d{3}\)?[\s\-]?\d{3}[\s\-]?\d{2}[\s\-]?\d{2})"
)
_NAME_LABEL = (
    r"(?:\b(?:телефон|тел|имя|фио|звон(?:ите|ок)?|пиш(?:ите|и)|напиш(?:ите|и)|"
    r"контакт(?:ы|а)?|телеграм\w*|telegram\w*|zalo|viber|whatsapp|skype|"
    r"linkedin|signal|discord|zoom)\b)"
)
_NAME_PATTERNS = [
    re.compile(
        rf"(?:{_NAME_LABEL})\s*[:\-–]?\s*"
        r"([А-ЯЁ][а-яё]{1,15}(?:\s+[А-ЯЁ][а-яё]{1,15})?)",
        re.IGNORECASE,
    ),
    re.compile(
        rf"([А-ЯЁ][а-яё]{{2,15}}(?:\s+[А-ЯЁ][а-яё]{{2,15}})?)"
        rf"\s*[,;:]?\s*(?:{_NAME_LABEL}\s*[:\-–]?\s*)?{_PHONE_LIKE}"
    ),
    re.compile(
        rf"(?<![@\-–])([A-Z][a-z]{{2,15}}(?:\s+[A-Z][a-z]{{2,15}})?)"
        rf"\s*[,;:]?\s*(?:{_NAME_LABEL}\s*[:\-–]?\s*)?{_PHONE_LIKE}"
    ),
]

_STOP_NAMES = {
    # Сервисы и мессенджеры
    "телеграм", "телеграмм", "телеграмс", "telegram", "telegrams", "telegrams",
    "телефон", "whatsapp", "вотсап", "viber", "вконтакте", "vk", "вк", "zalo",
    "skype", "zoom", "discord", "signal", "linkedin", "email", "mail", "e-mail",
    "call", "phone", "telegram", "телефона", "телефоны", "мобильный", "номер",
    "почта", "почту", "адрес", "тел", "телфону", "телефону", "ватсап", "вотсапп",
    "моб", "мобильн", "сот", "сотовый", "факс", "тг", "телега", "вб",
    # Обращения и служебные слова
    "привет", "здравствуйте", "добрый", "день", "вечер", "утро", "спасибо",
    "пишите", "напишите", "звоните", "свяжитесь", "контакт", "контакты", "контактное",
    "контактный", "откликайтесь", "откликнитесь", "подробнее", "пиши", "обращайтесь",
    "интересует", "интересен", "вопрос", "вопросы", "всегда", "нужно", "требуется",
    "ищем", "работаем", "собеседование", "встреча",
    "связь", "связаться", "звонок", "отдел", "офис", "компания", "работа", "вакансия",
    "вакансии", "заказ", "заказа", "доставка", "менеджер", "поддержка", "администратор",
    "реквизиты", "оплата", "стоимость", "цена", "зарплата", "зп", "график",
    "сайт", "наш", "ваш", "мой", "его", "её", "их", "этот", "вот", "там",
    "тут", "или", "в", "на", "по", "с", "к", "до", "от", "за", "для", "не", "и",
}


def _clean_name(candidate: str) -> str:
    """Проверяет кандидата и возвращает очищенное имя (или пустую строку)."""
    cleaned = candidate.strip(" .,!?:;-–—")
    if len(cleaned) < 3 or len(cleaned) > 40:
        return ""
    words = cleaned.split()
    if len(words) > 2:
        return ""
    # Служебные слова выбрасываем: из «Call John» останется «John»
    words = [word for word in words if word.lower() not in _STOP_NAMES]
    if not words:
        return ""
    # Имя — это слово с заглавной буквы, а не «Телефон:» или «Поддержка».
    for word in words:
        stripped = word.strip(".,!?:;-–—")
        if not stripped:
            return ""
        if not stripped[0].isupper():
            return ""
        if not re.fullmatch(r"[A-Za-zА-ЯЁа-яё\-]+", stripped):
            return ""
    return " ".join(words)


#: Признаки названия компании рядом с контактом.
_COMPANY_PATTERNS = [
    re.compile(
        r"(?:ООО|ОАО|ЗАО|ПАО|ГУП|МУП|ФГУП|ИП|OOO|OAO|ZAO|PAO|LLC|Ltd)\s*[«\"']?"
        r"([^\n«\"'.!?;]{2,60})",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:компания|фирма|организаци\w+|товарищество|группа компаний|"
        r"место работы|работаю в|работает в|работаем в)\s*[«\"']?"
        r"([^\n«\"'.!?;]{2,60})",
        re.IGNORECASE,
    ),
]

#: Служебные слова, после которых название компании обрывается.
_COMPANY_TAIL = re.compile(
    r"\s+(?:телефон|тел\b|тел\.|почта|e-?mail|mail\b|сайт|site\b|whatsapp|"
    r"viber|telegram|телеграм|вк|vk\b|instagram|контакт\w*|звон\w*|пиш\w*)",
    re.IGNORECASE,
)

#: Слова, которые не являются названием компании.
_COMPANY_STOP = {
    "и", "в", "на", "и", "по", "с", "от", "для", "это", "наш", "ваш", "мой",
    "работа", "работаем", "работает", "работаю", "занимаемся", "делаем", "услуги",
    "телефон", "почта", "сайт", "контакты", "контакт", "заказ", "заказы",
}


def _clean_company(value: str) -> str:
    """Приводит найденное название компании к аккуратному виду."""
    cleaned = value.strip(" .,;:!?-–—«»\"'")
    cleaned = cleaned.split("«")[0].split("»")[0]
    cleaned = re.split(r"[,;]|\.\s|\s\|\s", cleaned, maxsplit=1)[0]
    cleaned = _COMPANY_TAIL.split(cleaned)[0]
    cleaned = cleaned.strip(" .,;:!?-–—«»\"'")
    if not cleaned:
        return ""
    words = cleaned.split()
    if len(words) > 6:
        words = words[:6]
    while words and words[0].lower() in _COMPANY_STOP:
        words = words[1:]
    while words and words[-1].lower() in _COMPANY_STOP:
        words = words[:-1]
    if not words:
        return ""
    return " ".join(words)


def guess_company(text: str) -> str:
    """Ищет название компании в тексте (профиль, описание, сообщение)."""
    if not text:
        return ""
    for pattern in _COMPANY_PATTERNS:
        for match in pattern.finditer(text):
            company = _clean_company(match.group(1))
            if len(company) >= 3:
                return company
    return ""


#: Домены без схемы — «сайт: romashka.pro».
_BARE_DOMAIN = re.compile(
    r"(?<![\w.@\-])(?:www\.)?[a-zA-Z][a-zA-Z0-9\-]{1,60}\."
    r"(?:ru|com|net|org|pro|io|me|info|biz|shop|site|online|agency|company|рф|su)"
    r"(?![a-zA-Z0-9\-])",
    re.IGNORECASE,
)


def guess_website(text: str) -> str:
    """Ищет сайт в тексте (первый не-служебный адрес)."""
    if not text:
        return ""
    for raw, _start, _end in detectors.extract_websites(text):
        url = normalize.normalize_url(raw)
        if url and not _is_generic_site(url):
            return url
    for match in _BARE_DOMAIN.finditer(text):
        url = normalize.normalize_url(match.group(0))
        if url and not _is_generic_site(url):
            return url
    return ""


def _context_for(text: str, start: int, end: int, pad: int = 70) -> str:
    return text[max(0, start - pad): min(len(text), end + pad)].strip()


def _guess_name(text: str, start: int, end: int) -> str:
    """Пытается определить имя рядом с контактом."""
    window = text[max(0, start - 90): min(len(text), end + 40)]
    for pattern in _NAME_PATTERNS:
        for match in pattern.finditer(window):
            name = _clean_name(" ".join(match.group(1).split()))
            if name:
                return name.title() if name.islower() else name
    return ""


def _score_for(kind: str, context: str, extra: float = 0.0) -> float:
    score = BASE_SCORE.get(kind, 0.3)
    marker = _CONTEXT_MARKERS.get(kind)
    if marker and marker.search(context):
        score += 0.20
    score += extra
    return max(0.0, min(1.0, score))


def _is_generic_site(url: str) -> bool:
    return bool(_GENERIC_SITES.match(url.strip()))


def extract_contacts(
    text: str,
    *,
    platform: str = "",
    source_kind: str = "",
    default_region: str = "RU",
    phone_prefixes: list[str] | None = None,
) -> list[Contact]:
    """Извлекает контакты из текста.

    Возвращает список Contact с нормализованными значениями и оценкой
    достоверности (score от 0 до 1).

    phone_prefixes — если задан, оставляются только телефоны, нормализованный
    номер которых начинается с одного из префиксов (например, «+79»).
    """
    if not text or not text.strip():
        return []

    contacts: list[Contact] = []
    seen: set[tuple[str, str]] = set()
    #: Контакты вместе с их позициями в тексте — нужны для обогащения.
    placed: list[tuple[Contact, int, int]] = []

    def add(kind: str, raw: str, normalized: str, display: str, start: int, end: int, extra: float = 0.0) -> None:
        key = (kind, normalized)
        if not normalized or key in seen:
            return
        seen.add(key)
        context = _context_for(text, start, end)
        contact = Contact(
            kind=kind,
            value=raw,
            normalized=normalized,
            display=display,
            score=_score_for(kind, context, extra),
            name=_guess_name(text, start, end),
            context=context[:400],
            source_kind=source_kind,
            platform=platform,
        )
        contacts.append(contact)
        placed.append((contact, start, end))

    # --- Телефоны ---
    allowed_prefixes = tuple(phone_prefixes) if phone_prefixes else None
    for raw, start, end, weight in detectors.extract_phones(text, default_region):
        parsed = normalize.normalize_phone(raw, default_region)
        if not parsed:
            continue
        e164, pretty = parsed
        if allowed_prefixes and not e164.startswith(allowed_prefixes):
            # Номер не подходит по префиксу — отсекаем сразу.
            continue
        add(PHONE, raw, e164, pretty, start, end, extra=0.2 * (weight - 0.35))

    # --- Почта ---
    for raw, start, end in detectors.extract_emails(text):
        if not normalize.is_valid_email(raw):
            continue
        value = normalize.normalize_email(raw)
        add(EMAIL, raw, value, value, start, end)

    # --- Telegram ---
    for raw, start, end, is_link in detectors.extract_telegram(text):
        value = normalize.normalize_telegram(raw)
        if not value:
            continue
        add(TELEGRAM, raw, f"@{value}", f"@{value}", start, end, extra=0.15 if is_link else 0.0)

    # --- Telegram ID ---
    # Участник без публичного @username: контакт — его числовой id.
    for raw, start, end in detectors.extract_telegram_ids(text):
        value = raw.split(":", 1)[1].strip()
        if not value.isdigit():
            continue
        add(
            TELEGRAM_ID,
            raw,
            value,
            f"tg://openmessage?user_id={value}",
            start,
            end,
        )

    # --- VK ---
    for raw, start, end in detectors.extract_vk(text):
        value = normalize.normalize_vk(raw)
        if not value:
            continue
        add(VK, raw, value, value, start, end)

    # --- Другие мессенджеры ---
    for raw, start, end, messenger in detectors.extract_messengers(text):
        if messenger in {"whatsapp", "viber"}:
            number = raw.split(":", 1)[1]
            parsed = normalize.normalize_phone(number, default_region)
            if not parsed:
                continue
            e164, pretty = parsed
            if allowed_prefixes and not e164.startswith(allowed_prefixes):
                # Номер в мессенджере — тоже телефон, отсекаем по тому же правилу.
                continue
            add(OTHER_MESSENGER, raw, f"{messenger}:{e164}", f"{messenger}: {pretty}", start, end, extra=0.1)
        else:
            url = normalize.normalize_url(raw)
            if not url:
                continue
            add(OTHER_MESSENGER, raw, url, url, start, end)

    # --- Сайты ---
    for raw, start, end in detectors.extract_websites(text):
        url = normalize.normalize_url(raw)
        if not url or _is_generic_site(url):
            continue
        add(WEBSITE, raw, url, url, start, end)

    # --- Обогащение: компания, сайт, Telegram-ник --------------------------
    for contact, start, end in placed:
        window = text[max(0, start - 120): min(len(text), end + 90)]
        if contact.kind == TELEGRAM:
            # Ник сам по себе — уже известный Telegram-контакт.
            contact.meta["tg_username"] = contact.normalized.lstrip("@")
        if not contact.meta.get("company"):
            company = guess_company(window)
            if company:
                contact.meta["company"] = company
        if not contact.meta.get("website"):
            website = contact.normalized if contact.kind == WEBSITE else ""
            if not website:
                website = guess_website(window)
            if website:
                contact.meta["website"] = website

    contacts.sort(key=lambda c: c.score, reverse=True)
    return contacts
