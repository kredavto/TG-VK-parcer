"""Тесты извлечения контактов."""

from __future__ import annotations

import pytest

from contact_harvester.engine import extract_contacts
from contact_harvester.normalize import (
    is_valid_email,
    normalize_email,
    normalize_phone,
    normalize_telegram,
    normalize_url,
    normalize_vk,
)


def kinds_of(contacts):
    return {c.kind for c in contacts}


def by_kind(contacts, kind):
    return [c for c in contacts if c.kind == kind]


class TestPhonePrefixFilter:
    """Фильтр «оставить только +79…»: остальные номера отсекаются сразу."""

    def test_keeps_only_allowed_prefix(self):
        text = "Пишите +7 (917) 123-45-67 или +1 202-555-0143"
        contacts = by_kind(
            extract_contacts(text, phone_prefixes=["+79"]), "phone"
        )
        assert [c.normalized for c in contacts] == ["+79171234567"]

    def test_without_filter_keeps_all_phones(self):
        text = "Пишите +7 (917) 123-45-67 или +1 202-555-0143"
        contacts = by_kind(extract_contacts(text), "phone")
        assert len(contacts) == 2

    def test_other_contact_types_survive_filter(self):
        text = "Почта hr@example.ru, ник @hr_manager_kzn, сайт https://kazan-jobs.ru"
        contacts = extract_contacts(text, phone_prefixes=["+79"])
        assert kinds_of(contacts) >= {"email", "telegram", "website"}

    def test_foreign_phone_dropped_from_messenger_links(self):
        contacts = extract_contacts(
            "Пиши в viber://chat?number=%2B12025550143", phone_prefixes=["+79"]
        )
        assert not [c for c in contacts if c.kind == "messenger"]


class TestPhoneExtraction:
    def test_russian_phone_with_plus(self):
        contacts = by_kind(extract_contacts("Мой телефон +7 (917) 123-45-67"), "phone")
        assert len(contacts) == 1
        assert contacts[0].normalized == "+79171234567"

    def test_russian_phone_with_eight_prefix(self):
        contacts = by_kind(extract_contacts("Звоните 8 (917) 123-45-67"), "phone")
        assert contacts[0].normalized == "+79171234567"

    def test_phone_without_country_code(self):
        contacts = by_kind(extract_contacts("Номер 9171234567"), "phone")
        assert contacts[0].normalized == "+79171234567"

    def test_international_phone(self):
        contacts = by_kind(extract_contacts("Call me at +1 202-555-0143"), "phone")
        assert contacts[0].normalized == "+12025550143"

    def test_two_phones_in_one_text(self):
        contacts = by_kind(
            extract_contacts("Контакты: +7-903-000-11-22, 8 800 555 35 35"), "phone"
        )
        assert len(contacts) == 2

    def test_date_is_not_a_phone(self):
        assert by_kind(extract_contacts("Пост от 12.05.2023"), "phone") == []

    def test_price_is_not_a_phone(self):
        assert by_kind(extract_contacts("Стоимость 15000 рублей"), "phone") == []

    def test_order_number_is_not_a_phone(self):
        assert by_kind(extract_contacts("Заказ № 1234567890 от 15.11.2026"), "phone") == []

    def test_track_number_is_not_a_phone(self):
        assert by_kind(extract_contacts("Трек-номер 1234567890123"), "phone") == []

    def test_short_number_is_not_a_phone(self):
        assert by_kind(extract_contacts("Комната 12345"), "phone") == []

    def test_phone_in_context_scores_higher(self):
        weak = extract_contacts("Номер 9171234567")[0]
        strong = extract_contacts("Телефон: 9171234567")[0]
        assert strong.score > weak.score

    def test_uk_number(self):
        contacts = by_kind(extract_contacts("Tel: +44 20 7946 0958"), "phone")
        assert contacts[0].normalized == "+442079460958"

    def test_telegram_chat_link_id_is_not_a_phone(self):
        text = "Читайте пост - https://t.me/c/1839638859/27501"
        assert by_kind(extract_contacts(text), "phone") == []

    def test_telegram_bot_start_code_is_not_a_phone(self):
        text = "Залетайте: https://t.me/TowerTon_bot?start=2127162558"
        assert by_kind(extract_contacts(text), "phone") == []

    def test_telegram_startgroup_code_is_not_a_phone(self):
        text = "Добавьте бота: https://t.me/MyBot?startgroup=1839638859"
        assert by_kind(extract_contacts(text), "phone") == []

    def test_telegram_phone_link_is_still_a_phone(self):
        text = "Мой контакт https://t.me/+79171234567"
        contacts = by_kind(extract_contacts(text), "phone")
        assert contacts
        assert contacts[0].normalized == "+79171234567"

    def test_telegram_chat_id_ignored_despite_phone_marker(self):
        text = (
            "смотрите в правилах публикаций:\n"
            "https://t.me/c/1839638859/27501\n\n"
            "По вопросам рекламы пишите @marinaauniverse"
        )
        assert by_kind(extract_contacts(text), "phone") == []


class TestEmailExtraction:
    def test_plain_email(self):
        contacts = by_kind(extract_contacts("Пишите на ivan.petrov@example.com"), "email")
        assert contacts[0].normalized == "ivan.petrov@example.com"

    def test_email_case_is_normalized(self):
        contacts = by_kind(extract_contacts("Mail: Ivan.Petrov@Example.COM"), "email")
        assert contacts[0].normalized == "ivan.petrov@example.com"

    def test_obfuscated_email(self):
        contacts = by_kind(extract_contacts("Почта ivan (at) example (dot) com"), "email")
        assert contacts[0].normalized == "ivan@example.com"

    def test_invalid_emails_rejected(self):
        assert by_kind(extract_contacts("a..b@example.com"), "email") == []
        assert by_kind(extract_contacts("user@domain."), "email") == []
        assert by_kind(extract_contacts("user@domain.c"), "email") == []

    def test_is_valid_email_helper(self):
        assert is_valid_email("a@b.ru")
        assert not is_valid_email("a@b")
        assert not is_valid_email("@b.ru")


class TestTelegramExtraction:
    def test_handle(self):
        contacts = by_kind(extract_contacts("Пишите @hr_manager_kzn"), "telegram")
        assert contacts[0].normalized == "@hr_manager_kzn"

    def test_link(self):
        contacts = by_kind(extract_contacts("Подписной: https://t.me/some_channel"), "telegram")
        assert contacts[0].normalized == "@some_channel"

    def test_t_me_s_link_is_not_a_contact(self):
        # Превью-ссылка t.me/s/<name> указывает на канал, а не на человека
        assert by_kind(extract_contacts("https://t.me/s/channel_name"), "telegram") == []

    def test_normalize_telegram_variants(self):
        assert normalize_telegram("@Durov") == "durov"
        assert normalize_telegram("https://t.me/durov") == "durov"
        assert normalize_telegram("t.me/durov?start=1") == "durov"
        assert normalize_telegram("https://t.me/+invite") == ""


class TestVKExtraction:
    def test_profile_link(self):
        contacts = by_kind(extract_contacts("Мы здесь https://vk.com/durov"), "vk")
        assert contacts[0].normalized == "durov"

    def test_club_id(self):
        contacts = by_kind(extract_contacts("Сообщество club123456789"), "vk")
        assert contacts[0].normalized == "club123456789"

    def test_normalize_vk_variants(self):
        assert normalize_vk("https://m.vk.com/durov") == "durov"
        assert normalize_vk("vk.ru/public123") == "public123"
        assert normalize_vk("id42") == "id42"


class TestWebsiteAndMessenger:
    def test_website_is_extracted(self):
        contacts = by_kind(extract_contacts("Сайт: https://example-site.ru/vacancy"), "website")
        assert contacts[0].normalized == "https://example-site.ru/vacancy"

    def test_social_link_is_not_plain_website(self):
        kinds = kinds_of(extract_contacts("https://instagram.com/somepage"))
        assert "website" not in kinds

    def test_whatsapp_link(self):
        contacts = by_kind(extract_contacts("WhatsApp: wa.me/79261234567"), "messenger")
        assert contacts[0].normalized == "whatsapp:+79261234567"

    def test_normalize_url(self):
        assert normalize_url("example.ru/path/") == "https://example.ru/path"
        assert normalize_url("HTTPS://Example.RU") == "https://example.ru"


class TestScoringAndNames:
    def test_score_within_range(self):
        for contact in extract_contacts(
            "Пишите @user_name, звоните +7 917 123 45 67, почта a@b.ru"
        ):
            assert 0.0 <= contact.score <= 1.0

    def test_service_word_is_not_a_name(self):
        contacts = extract_contacts("Контакты: +7-903-000-11-22")
        assert contacts[0].name == ""

    def test_name_detected_near_phone(self):
        contacts = by_kind(extract_contacts("Иван Петров, телефон +7 917 123 45 67"), "phone")
        assert contacts[0].name == "Иван Петров"

    @pytest.mark.parametrize(
        "text,expected",
        [
            ("Имя: Анна Смирнова +7 (999) 000-11-22", "Анна Смирнова"),
            ("Пишите: Сергей +79261234567", "Сергей"),
            ("Call John +1 202-555-0143", "John"),
            # Улица и «Код 95» — не имена
            ("улица Карасу 35, ориентир кинотеатр\nКонтакты: +998-88-111-02-42", ""),
            ("✔️ Код 95\n📱 +38 073 800 03 88", ""),
            ("Стоимость: 7 000 000 сум\n+998 93 155 30 15", ""),
            # Обрезанные служебные слова не должны давать имя
            ("ТЕЛЕФОНУ 8 495 933 68 05", ""),
            ("Тел: 8 495 933 68 05", ""),
            ("Ватсап: +7 917 123 45 67", ""),
            ("Контактный телефон +7 917 123 45 67", ""),
            ("Откликайтесь по номеру +7 917 123 45 67", ""),
            ("Подробнее по телефону +7 917 123 45 67", ""),
        ],
    )
    def test_name_edge_cases(self, text, expected):
        contacts = by_kind(extract_contacts(text), "phone")
        assert contacts, "телефон должен быть найден"
        assert contacts[0].name == expected

    def test_empty_text(self):
        assert extract_contacts("") == []
        assert extract_contacts("   ") == []


class TestNormalization:
    def test_normalize_phone_invalid(self):
        assert normalize_phone("abc") is None
        assert normalize_phone("123") is None

    def test_normalize_email_strips_punctuation(self):
        assert normalize_email("a@b.ru.") == "a@b.ru"

    def test_phone_formatting_variants_agree(self):
        first = normalize_phone("+7 917 123 45 67")
        second = normalize_phone("89171234567")
        assert first is not None and second is not None
        assert first[0] == second[0]


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


class TestCompanyAndWebsite:
    """Компания и сайт достаются из текста рядом с контактом."""

    def test_company_is_found_near_contact(self):
        text = "ООО «Ромашка», тел. +7 (917) 123-45-67"
        phones = by_kind(extract_contacts(text), "phone")
        assert phones
        assert phones[0].meta.get("company") == "Ромашка"

    def test_company_from_word_company(self):
        text = "Компания ТехноСфера, пишите ivan@example.ru"
        emails = by_kind(extract_contacts(text), "email")
        assert emails
        assert emails[0].meta.get("company") == "ТехноСфера"

    def test_website_near_contact_is_kept(self):
        text = "Звоните +7 (917) 123-45-67, сайт: romashka.pro"
        phones = by_kind(extract_contacts(text), "phone")
        assert phones
        assert phones[0].meta.get("website") == "https://romashka.pro"

    def test_telegram_contact_keeps_username(self):
        contacts = by_kind(extract_contacts("Пишите @durov"), "telegram")
        assert contacts
        assert contacts[0].meta.get("tg_username") == "durov"

    def test_website_contact_points_to_itself(self):
        contacts = by_kind(extract_contacts("Наш сайт: https://romashka.pro"), "website")
        assert contacts
        assert contacts[0].meta.get("website") == "https://romashka.pro"
