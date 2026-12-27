"""CLI системы сбора контактов."""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from . import __version__, exporters
from .config import Config, load_config
from .http_client import HttpClient
from .models import CollectStats
from .pipeline import Collector, load_suppressions
from .sources.telegram import TelegramMTProtoSource, TelegramWebSource
from .sources.telegram_bot import TelegramBotError, TelegramBotSource
from .sources.vk import VKOfficialSource
from .storage import Storage


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stderr,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def _print(message: str) -> None:
    print(message, flush=True)


def _parse_targets(values: list[str] | None) -> list[str]:
    """Принимает цели и через запятую, и отдельными аргументами."""
    targets: list[str] = []
    for value in values or []:
        for part in value.split(","):
            cleaned = part.strip()
            if cleaned:
                targets.append(cleaned)
    return targets


def _read_targets_file(path: str) -> list[str]:
    """Читает цели из файла: одна на строку, «#» — комментарий."""
    file_path = Path(path)
    if not file_path.is_file():
        _print(f"Файл с целями не найден: {file_path}")
        return []
    targets: list[str] = []
    for line in file_path.read_text(encoding="utf-8").splitlines():
        cleaned = line.strip()
        if cleaned and not cleaned.startswith("#"):
            targets.append(cleaned)
    return targets


def _collect_targets(args: argparse.Namespace) -> list[str]:
    """Собирает цели из аргументов и файла."""
    targets = _parse_targets(args.targets)
    if getattr(args, "file", None):
        targets.extend(_read_targets_file(args.file))
    # Убираем дубли, сохраняя порядок
    seen: set[str] = set()
    unique: list[str] = []
    for target in targets:
        if target not in seen:
            seen.add(target)
            unique.append(target)
    return unique


def _make_collector(cfg: Config, args: argparse.Namespace) -> tuple[Collector, Storage]:
    storage = Storage(cfg.db_path)
    suppressions = load_suppressions(cfg.suppress_file)
    collector = Collector(
        storage,
        default_region=cfg.default_region,
        suppressions=suppressions,
        min_score=args.min_score,
        phone_prefixes=cfg.phone_prefixes,
        on_progress=_print,
    )
    return collector, storage


def _summary(stats: CollectStats) -> None:
    _print("")
    _print("Итог:")
    _print(f"  элементов просмотрено : {stats.items_seen}")
    _print(f"  новых элементов        : {stats.items_new}")
    _print(f"  контактов найдено     : {stats.contacts_found}")
    _print(f"  привязок сохранено    : {stats.hits}")
    _print(f"  HTTP-запросов         : {stats.requests}")
    if stats.errors:
        _print(f"  ошибок                : {len(stats.errors)}")
        for error in stats.errors[:10]:
            _print(f"    - {error}")


# --- Команды --------------------------------------------------------------
def _pick_backend(requested: str, cfg: Config) -> str:
    """Выбирает режим Telegram: mtproto -> bot -> web (или как задано явно)."""
    if requested == "auto":
        if cfg.telegram_mtproto_ready:
            return "mtproto"
        if cfg.telegram_bot_ready:
            return "bot"
        return "web"
    if requested == "mtproto" and not cfg.telegram_mtproto_ready:
        return "web"
    return requested


def cmd_telegram(args: argparse.Namespace, cfg: Config) -> int:
    targets = _collect_targets(args)
    backend = _pick_backend(args.backend, cfg)

    if args.backend == "mtproto" and not cfg.telegram_mtproto_ready:
        _print(
            "MTProto недоступен: нужны CH_TELEGRAM_API_ID и CH_TELEGRAM_API_HASH. "
            "Использую веб-превью."
        )

    if backend == "bot" and not cfg.telegram_bot_ready:
        _print(
            "Не задан CH_TELEGRAM_BOT_TOKEN.\n"
            "Вход через бота: впишите токен в .env (токен выдаёт @BotFather):\n"
            "  CH_TELEGRAM_BOT_TOKEN=1234567890:AA..."
        )
        return 2

    if args.check:
        if backend == "mtproto":
            source = TelegramMTProtoSource(  # type: ignore[assignment]
                api_id=cfg.telegram_api_id or 0,
                api_hash=cfg.telegram_api_hash or "",
                phone=cfg.telegram_phone,
                session_path=str(cfg.telegram_mtproto_session),
                bot_username=cfg.telegram_bot_username,
            )
            try:
                info = source.account()
            except Exception as exc:  # noqa: BLE001
                _print(f"Вход не выполнен: {exc}")
                return 1
            _print(
                f"Вход через MTProto: {info.get('first_name') or ''} "
                f"{info.get('last_name') or ''} (id {info.get('id')})"
            )
            for target in targets:
                try:
                    _print(f"  {target}: бот — {source.bot_membership(target)}")
                except Exception as exc:  # noqa: BLE001
                    _print(f"  {target}: статус не определён — {exc}")
            return 0
        if backend == "bot":
            with HttpClient(
                user_agent=cfg.user_agent,
                rate_limit=cfg.rate_limit,
                timeout=cfg.timeout,
                max_retries=cfg.max_retries,
            ) as client:
                source = TelegramBotSource(
                    client,
                    cfg.telegram_bot_token or "",
                    state_path=cfg.telegram_bot_state,
                )
                try:
                    identity = source.identity()
                except TelegramBotError as exc:
                    _print(f"Вход не выполнен: {exc}")
                    return 1
                _print(
                    f"Вход через бота: @{identity.get('username')} "
                    f"(id {identity.get('id')}, имя: {identity.get('first_name') or '—'})"
                )
                if args.check:
                    _print("Токен принят Telegram — вход подтверждён.")
                    for target in targets:
                        try:
                            resolved = source.resolve(target)
                        except TelegramBotError as exc:
                            _print(f"  {target}: чат недоступен — {exc}")
                            continue
                        _print(
                            f"  {target}: {resolved.title} — бот в чате: "
                            f"{resolved.meta.get('member_status')}"
                        )
                    return 0
                if not targets:
                    _print("Укажите цели: ch telegram --backend bot @channel -l 200")
                    return 0

    if not targets:
        _print("Укажите цели: ch telegram t.me/durov t.me/channel -l 200")
        return 2

    collector, storage = _make_collector(cfg, args)
    try:
        with HttpClient(
            user_agent=cfg.user_agent,
            rate_limit=cfg.rate_limit,
            timeout=cfg.timeout,
            max_retries=cfg.max_retries,
        ) as client:
            if backend == "mtproto":
                source = TelegramMTProtoSource(  # type: ignore[assignment]
                    api_id=cfg.telegram_api_id or 0,
                    api_hash=cfg.telegram_api_hash or "",
                    phone=cfg.telegram_phone,
                    session_path=str(cfg.telegram_mtproto_session),
                    bot_username=cfg.telegram_bot_username,
                    members=getattr(cfg, "telegram_members", True),
                    members_scan=getattr(cfg, "telegram_members_scan", 20000),
                    reactions_scan=getattr(cfg, "telegram_reactions_scan", 2000),
                    bios_scan=getattr(cfg, "telegram_bios_scan", 0),
                    global_search=getattr(cfg, "telegram_global_search", True),
                    global_search_pages=getattr(cfg, "telegram_global_search_pages", 5),
                    id_contacts=getattr(cfg, "telegram_id_contacts", True),
                    related_chats=getattr(cfg, "telegram_related_chats", True),
                    related_chats_max=getattr(cfg, "telegram_related_chats_max", 12),
                    related_members=getattr(cfg, "telegram_related_members", 1500),
                    related_seconds=getattr(cfg, "telegram_related_seconds", 600),
                    linked_members=getattr(cfg, "telegram_linked_members", 5000),
                    comment_threads=getattr(cfg, "telegram_comment_threads", 400),
                    flood_wait_budget=getattr(cfg, "telegram_flood_wait_budget", 240),
                    max_flood_wait=getattr(cfg, "telegram_max_flood_wait", 120),
                    linked_groups=getattr(cfg, "telegram_linked_groups", 25),
                    related_cards=getattr(cfg, "telegram_related_cards", 60),
                    recommendations=getattr(cfg, "telegram_recommendations", 10),
                    search_queries=getattr(cfg, "telegram_search_queries", 12),
                    chat_reactions=getattr(cfg, "telegram_chat_reactions", True),
                    related_comments=getattr(cfg, "telegram_related_comments", 12),
                    account_contacts=getattr(cfg, "telegram_account_contacts", 0),
                    bot_token=getattr(cfg, "telegram_bot_token", "") or None,
                    excluded_file=str(getattr(cfg, "telegram_excluded_file", "") or "") or None,
                )
            elif backend == "bot":
                source = TelegramBotSource(  # type: ignore[assignment]
                    client,
                    cfg.telegram_bot_token or "",
                    state_path=cfg.telegram_bot_state,
                )
            else:
                source = TelegramWebSource(client)

            _print(f"Режим Telegram: {backend}")
            try:
                stats = collector.collect_many(
                    source, targets, limit=args.limit, skip_existing=not args.no_skip
                )
            finally:
                close = getattr(source, "close", None)
                if callable(close):
                    close()
            stats.requests = client.request_count
            _summary(stats)
    finally:
        storage.close()
    return 0


def cmd_vk(args: argparse.Namespace, cfg: Config) -> int:
    targets = _collect_targets(args)
    if not targets:
        _print("Укажите цели: ch vk vk.com/durov vk.com/club1 -l 100")
        return 2
    if not cfg.vk_token:
        _print(
            "Не задан CH_VK_ACCESS_TOKEN.\n"
            "Получите сервисный ключ: https://vk.com/edit?act=create_app -> "
            "«Настройки» -> «Ключи» (или пользовательский токен)."
        )
        return 2

    collector, storage = _make_collector(cfg, args)
    try:
        with HttpClient(
            user_agent=cfg.user_agent,
            rate_limit=cfg.rate_limit,
            timeout=cfg.timeout,
            max_retries=cfg.max_retries,
        ) as client:
            source = VKOfficialSource(client, cfg.vk_token)
            stats = collector.collect_many(source, targets, limit=args.limit, skip_existing=not args.no_skip)
            stats.requests = client.request_count
            _summary(stats)
    finally:
        storage.close()
    return 0


def cmd_export(args: argparse.Namespace, cfg: Config) -> int:
    if not Path(cfg.db_path).exists():
        _print(f"База не найдена: {cfg.db_path}. Сначала выполните сбор.")
        return 1

    kinds = _parse_targets(args.kinds) or None
    with Storage(cfg.db_path) as storage:
        contacts = storage.list_contacts(kinds=kinds, min_score=args.min_score)
        hits = storage.list_hits(kinds=kinds, min_score=args.min_score)

    if not contacts:
        _print("Контактов не найдено — нечего выгружать.")
        return 0

    out_path = Path(args.output) if args.output else cfg.output_dir / "contacts.xlsx"
    paths = exporters.export(out_path, contacts, hits, fmt=args.format)

    _print(f"Выгружено контактов: {len(contacts)} (привязок: {len(hits)})")
    for path in paths:
        _print(f"  -> {path}")
    return 0


def cmd_stats(args: argparse.Namespace, cfg: Config) -> int:
    if not Path(cfg.db_path).exists():
        _print(f"База не найдена: {cfg.db_path}")
        return 1
    with Storage(cfg.db_path) as storage:
        stats = storage.stats()

    _print(f"База: {cfg.db_path}")
    _print(f"  контактов : {stats['contacts']}")
    _print(f"  элементов : {stats['items']}")
    _print(f"  привязок  : {stats['links']}")
    if stats["by_kind"]:
        _print("  по типам:")
        for kind, count in stats["by_kind"].items():
            _print(f"    {kind:12} {count}")
    if stats["by_source"]:
        _print("  по источникам:")
        for source, count in stats["by_source"].items():
            _print(f"    {source:36} {count}")
    return 0


def cmd_test(args: argparse.Namespace, cfg: Config) -> int:
    """Быстрая проверка извлечения без обращения к сети."""
    from .engine import extract_contacts

    samples = [
        "Пишите мне в телеграм @durov или на +7 (999) 123-45-67, почта ivan@example.com",
        "Контакты: +7-903-000-11-22. Звоните с 9 до 18.",
        "Заказ № 1234567890 от 12.05.2023, стоимость 15000 руб.",
    ]
    for text in samples:
        _print(f"» {text}")
        contacts = extract_contacts(text, platform="test")
        if not contacts:
            _print("   (контактов нет)")
        for contact in contacts:
            _print(f"   {contact.kind:10} {contact.display:32} score={contact.score:.2f}")
        _print("")
    return 0


# --- Разбор аргументов ---------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ch",
        description="Сбор контактов из открытых чатов Telegram и сообществ VK",
    )
    parser.add_argument("--version", action="version", version=f"contact-harvester {__version__}")
    parser.add_argument("-v", "--verbose", action="store_true", help="подробный лог")
    parser.add_argument("--db", help="путь к базе SQLite")
    parser.add_argument("--min-score", type=float, default=0.0, help="минимальная оценка контакта (0..1)")
    parser.add_argument("--env-file", default=".env", help="файл с переменными окружения")

    sub = parser.add_subparsers(dest="command", required=True)

    tg = sub.add_parser("telegram", help="сбор из открытых чатов Telegram")
    tg.add_argument("targets", nargs="*", help="@username, t.me/chat (через запятую тоже можно)")
    tg.add_argument("-f", "--file", help="файл со списком целей (одна на строку)")
    tg.add_argument("-l", "--limit", type=int, default=200, help="максимум сообщений на источник")
    tg.add_argument(
        "--backend",
        choices=["auto", "web", "mtproto", "bot"],
        default="auto",
        help=(
            "auto — mtproto, иначе бот, иначе веб-превью; "
            "web — публичное превью без авторизации; "
            "mtproto — Telethon; "
            "bot — вход по токену своего бота (CH_TELEGRAM_BOT_TOKEN)"
        ),
    )
    tg.add_argument(
        "--check",
        action="store_true",
        help="только проверить вход (для --backend bot) и выйти",
    )
    tg.add_argument("--no-skip", action="store_true", help="не пропускать уже обработанные сообщения")
    tg.set_defaults(func=cmd_telegram)

    vk = sub.add_parser("vk", help="сбор из сообществ VK")
    vk.add_argument("targets", nargs="*", help="vk.com/club1, durov, public123")
    vk.add_argument("-f", "--file", help="файл со списком целей (одна на строку)")
    vk.add_argument("-l", "--limit", type=int, default=200, help="максимум записей на источник")
    vk.add_argument("--no-skip", action="store_true", help="не пропускать уже обработанные записи")
    vk.set_defaults(func=cmd_vk)

    ex = sub.add_parser("export", help="выгрузка найденных контактов")
    ex.add_argument("-o", "--output", help="путь к файлу (xlsx, csv или json)")
    ex.add_argument("-f", "--format", choices=["xlsx", "csv", "json"], default="xlsx")
    ex.add_argument("-k", "--kinds", nargs="*", help="типы контактов: phone email telegram vk")
    ex.set_defaults(func=cmd_export)

    st = sub.add_parser("stats", help="статистика по базе")
    st.set_defaults(func=cmd_stats)

    ts = sub.add_parser("test", help="проверка извлечения на примерах")
    ts.set_defaults(func=cmd_test)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _setup_logging(args.verbose)

    cfg = load_config(args.env_file)
    if args.db:
        cfg.db_path = Path(args.db)
    cfg.ensure_dirs()

    try:
        return int(args.func(args, cfg) or 0)
    except KeyboardInterrupt:
        _print("\nПрервано пользователем.")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
