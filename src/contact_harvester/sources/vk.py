"""Источник VK через официальный API (v5.199).

Требуется access token: сервисный (для открытых данных) или пользовательский.
Читает записи со стены сообщества, комментарии к ним и описание сообщества.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Iterator

from ..http_client import HttpClient
from ..models import RawItem, Source
from .base import BaseSource

logger = logging.getLogger(__name__)

API_VERSION = "5.199"
API_BASE = "https://api.vk.com/method"

#: Поля, которые нужны для карточки сообщества (описание, контакты, ссылки).
GROUP_FIELDS = "screen_name,description,contacts,links,site,members_count,is_closed,status"
#: Поля профиля пользователя.
USER_FIELDS = "screen_name,first_name,last_name,about_info,site,contacts"

_VK_URL_RE = re.compile(
    r"^(?:https?://)?(?:www\.|m\.)?(?:vk\.com|vk\.ru)/(?P<target>[A-Za-z0-9_\.][A-Za-z0-9_\.\-]*)",
    re.IGNORECASE,
)
_WALL_POST_RE = re.compile(r"^wall(?P<owner>-?\d+)(?:_(?P<post>\d+))?$", re.IGNORECASE)


@dataclass(slots=True)
class VKTarget:
    """Разобранная цель для VK."""

    owner_id: int
    screen_name: str = ""
    kind: str = "community"  # community | user
    is_id_form: bool = False


def parse_vk_target(target: str) -> VKTarget:
    """Разбирает цель: durov, vk.com/durov, club123, public456, id789, -123."""
    raw = target.strip()
    if not raw:
        raise ValueError("Пустая цель VK")

    match = _VK_URL_RE.match(raw)
    screen = ""
    if match:
        screen = match.group("target")
    elif raw.lower().startswith(("id", "club", "public", "event")):
        screen = raw
    elif re.fullmatch(r"-?\d+", raw):
        screen = raw
    else:
        screen = raw.lstrip("@").split("/")[0]

    screen = screen.strip().strip("/")
    if not screen:
        raise ValueError(f"Не удалось разобрать цель VK: {target}")

    lowered = screen.lower()

    # Ссылка на конкретную запись: wall-1_2 / wall123_456
    wall = _WALL_POST_RE.match(lowered)
    if wall:
        owner = int(wall.group("owner"))
        return VKTarget(
            owner_id=owner,
            screen_name="",
            kind="community" if owner < 0 else "user",
            is_id_form=True,
        )

    if re.fullmatch(r"-?\d+", lowered):
        owner = int(lowered)
        return VKTarget(owner_id=owner, screen_name="", kind="user" if owner > 0 else "community", is_id_form=True)

    for prefix in ("public", "club", "event"):
        if lowered.startswith(prefix) and lowered[len(prefix):].isdigit():
            owner = int(lowered[len(prefix):])
            return VKTarget(owner_id=-owner, screen_name="", kind="community", is_id_form=True)

    if lowered.startswith("id") and lowered[2:].isdigit():
        return VKTarget(owner_id=int(lowered[2:]), screen_name="", kind="user", is_id_form=True)

    return VKTarget(owner_id=0, screen_name=screen, kind="community", is_id_form=False)


class VKOfficialSource(BaseSource):
    """Чтение открытых сообществ и профилей VK через официальный API."""

    platform = "vk"

    def __init__(self, client: HttpClient, access_token: str) -> None:
        if not access_token:
            raise ValueError(
                "Для VK нужен access token. Укажите CH_VK_ACCESS_TOKEN в .env "
                "(сервисный или пользовательский токен VK)."
            )
        self.client = client
        self.access_token = access_token
        self._owner_cache: dict[int, dict[str, Any]] = {}
        #: Сервисный ключ не умеет читать комментарии (ошибка 1051) — не тратим запросы.
        self._comments_enabled = True

    # --- Вызов API --------------------------------------------------------
    def _call(self, method: str, **params: Any) -> dict[str, Any]:
        payload = {
            "access_token": self.access_token,
            "v": API_VERSION,
            **params,
        }
        response = self.client.get(f"{API_BASE}/{method}", params=payload)
        data = response.json()
        if "error" in data:
            error = data["error"]
            raise VKApiError(
                method=method,
                code=int(error.get("error_code", 0)),
                message=str(error.get("error_msg", "неизвестная ошибка")),
            )
        return data.get("response", {})

    # --- Источник ---------------------------------------------------------
    def resolve(self, target: str) -> Source:
        parsed = parse_vk_target(target)
        owner_id, info = self._resolve(parsed)
        screen = info.get("screen_name") or parsed.screen_name
        title = info.get("name") or _profile_name(info)
        return Source(
            platform=self.platform,
            key=str(owner_id),
            title=title or screen or str(owner_id),
            url=f"https://vk.com/{screen}" if screen else f"https://vk.com/club{abs(owner_id)}",
            meta={
                "backend": "vk_api",
                "screen_name": screen,
                "owner_id": owner_id,
                "kind": "community" if owner_id < 0 else "user",
                "description": info.get("description", ""),
                "contacts": info.get("contacts", {}),
                "links": info.get("links", ""),
                "site": info.get("site", ""),
                "members_count": info.get("members_count"),
                "is_closed": info.get("is_closed"),
                "website": str(info.get("site") or ""),
                "company": _vk_company(info),
            },
        )

    def _resolve(self, parsed: VKTarget) -> tuple[int, dict[str, Any]]:
        """Возвращает owner_id (со знаком) и карточку сообщества/профиля.

        owner_id отрицательный у сообщества и положительный у пользователя —
        именно так VK различает стены в wall.get.
        """
        owner_id = parsed.owner_id or self._resolve_screen_name(parsed.screen_name)
        if owner_id < 0:
            return owner_id, self._group_info(abs(owner_id))
        if owner_id > 0:
            return owner_id, self._user_info(owner_id)
        raise VKApiError(
            method="resolve",
            code=100,
            message=(
                f"Не удалось определить сообщество или пользователя по имени «{parsed.screen_name}». "
                "Проверьте адрес или используйте числовой id (club123 / public123 / id123)."
            ),
        )

    def _resolve_screen_name(self, domain: str) -> int:
        """Резолвит короткое имя (durov, prostojob) в owner_id со знаком.

        Порядок проб важен: не все методы доступны с тем ключом, который задан
        в CH_VK_ACCESS_TOKEN.

        1. ``groups.getById`` — сообщество по имени; работает и с сервисным ключом.
        2. ``users.get`` — принимает имя пользовательской страницы.
        3. ``utils.resolveScreenName`` — работает только с пользовательским токеном.
        """
        if not domain:
            return 0

        try:
            groups = self._call("groups.getById", group_ids=domain)
            items = groups.get("groups") or []
            if items:
                group_id = int(items[0].get("id") or 0)
                if group_id:
                    return -group_id
        except VKApiError as exc:
            logger.debug("groups.getById не разобрал %s: %s", domain, exc)

        try:
            users = self._call("users.get", user_ids=domain)
            items = users if isinstance(users, list) else (users.get("items") or users.get("profiles") or [])
            if items:
                user_id = int(items[0].get("id") or 0)
                if user_id:
                    return user_id
        except VKApiError as exc:
            logger.debug("users.get не разобрал %s: %s", domain, exc)

        try:
            data = self._call("utils.resolveScreenName", screen_name=domain)
        except VKApiError as exc:
            logger.debug("utils.resolveScreenName не разобрал %s: %s", domain, exc)
            return 0

        object_id = int(data.get("object_id") or 0)
        kind = str(data.get("type") or "")
        if kind == "user":
            return object_id
        if kind in ("group", "club", "event"):
            return -object_id
        return 0

    def _group_info(self, group_id: int) -> dict[str, Any]:
        groups = self._call("groups.getById", group_ids=str(group_id), fields=GROUP_FIELDS)
        items = groups.get("groups") or []
        return items[0] if items else {}

    def _user_info(self, user_id: int) -> dict[str, Any]:
        data = self._call("users.get", user_ids=str(user_id), fields=USER_FIELDS)
        if isinstance(data, list):
            return data[0] if data else {}
        items = data.get("items") or data.get("profiles") or []
        return items[0] if items else {}

    def iter_items(self, source: Source, limit: int = 500) -> Iterator[RawItem]:
        owner_id = int(source.meta.get("owner_id") or source.key)
        produced = 0
        rows: list[RawItem] = []

        # 1. Описание сообщества — часто содержит контакты
        description = str(source.meta.get("description") or "")
        site = str(source.meta.get("site") or "")
        contacts = source.meta.get("contacts") or {}
        contact_lines = []
        if isinstance(contacts, dict):
            for key, value in contacts.items():
                if value:
                    contact_lines.append(f"{key}: {value}")
        links = str(source.meta.get("links") or "")
        bio_text = "\n".join(
            part for part in [description, site, *contact_lines, links] if part
        )
        if bio_text.strip():
            rows.append(
                RawItem(
                    platform=self.platform,
                    source_key=source.key,
                    external_id=f"bio:{source.key}",
                    text=bio_text,
                    kind="bio",
                    url=source.url,
                    author=source.title,
                    published_at="",
                    meta={"backend": "vk_api", "website": site},
                )
            )
            produced += 1

        # 2. Записи со стены
        offset = 0
        while produced < limit:
            batch = min(100, limit - produced)
            try:
                response = self._call(
                    "wall.get",
                    owner_id=owner_id,
                    count=batch,
                    offset=offset,
                    extended=1,
                    fields="description",
                )
            except VKApiError as exc:
                if exc.code == 28:
                    logger.warning(
                        "wall.get отвергнут (код 28) — ключ в .env устарел или отозван. "
                        "Обновите CH_VK_ACCESS_TOKEN в настройках приложения VK ID "
                        "(раздел «Приложение» → «Сервисный ключ доступа»)."
                    )
                else:
                    logger.warning("wall.get не удался для %s: %s", source.key, exc)
                break

            items = response.get("items") or []
            if not items:
                break

            profiles = {
                str(p.get("id")): p for p in (response.get("profiles") or [])
            }
            groups = {
                str(g.get("id")): g for g in (response.get("groups") or [])
            }

            for post in items:
                text = str(post.get("text") or "")
                author_id = str(post.get("from_id") or "")
                author = ""
                if author_id in groups:
                    author = groups[author_id].get("name", "")
                elif author_id in profiles:
                    author = _profile_name(profiles[author_id])
                if not text.strip():
                    continue

                post_id = post.get("id")
                rows.append(
                    RawItem(
                        platform=self.platform,
                        source_key=source.key,
                        external_id=str(post_id),
                        text=text,
                        kind="post",
                        url=f"https://vk.com/wall{owner_id}_{post_id}",
                        author=author,
                        author_id=author_id,
                        published_at=_vk_date(post.get("date")),
                        meta={
                            "backend": "vk_api",
                            "comments_count": (post.get("comments") or {}).get("count", 0),
                            "likes": (post.get("likes") or {}).get("count", 0),
                            "views": (post.get("views") or {}).get("count", 0),
                            "reposts": (post.get("reposts") or {}).get("count", 0),
                        },
                    )
                )
                produced += 1
                if produced >= limit:
                    break

            if len(items) < batch:
                break
            offset += batch

        # 3. Комментарии к последним записям
        if produced < limit:
            rows.extend(self._iter_comments(source, owner_id, limit - produced))

        # 4. Профили авторов: ник, компания (место работы) и сайт
        profiles = self._author_profiles({row.author_id for row in rows if row.author_id})
        for row in rows:
            profile = profiles.get(row.author_id)
            if not profile:
                continue
            if profile.get("username"):
                row.meta["author_username"] = profile["username"]
            if profile.get("company"):
                row.meta["company"] = profile["company"]
            if profile.get("website"):
                row.meta["website"] = profile["website"]

        for row in rows:
            yield row

    def _author_profiles(self, user_ids: set[str]) -> dict[str, dict]:
        """Профили авторов: ник, компания (место работы) и сайт."""
        profiles: dict[str, dict] = {}
        ids = [uid for uid in user_ids if uid.isdigit() and int(uid) > 0]
        for start in range(0, len(ids), 100):
            chunk = ids[start:start + 100]
            try:
                data = self._call(
                    "users.get", user_ids=",".join(chunk), fields=USER_FIELDS
                )
            except VKApiError as exc:
                logger.info("users.get не удался: %s", exc)
                continue
            items = (
                data
                if isinstance(data, list)
                else (data.get("items") or data.get("profiles") or [])
            )
            for profile in items:
                uid = str(profile.get("id") or "")
                if not uid:
                    continue
                profiles[uid] = {
                    "username": str(profile.get("screen_name") or ""),
                    "company": _vk_company(profile),
                    "website": str(profile.get("site") or ""),
                }
        return profiles

    def _iter_comments(self, source: Source, owner_id: int, budget: int) -> Iterator[RawItem]:
        """Читает комментарии к записям сообщества."""
        if not self._comments_enabled:
            return

        try:
            wall = self._call("wall.get", owner_id=owner_id, count=20, extended=1)
        except VKApiError as exc:
            logger.info("Комментарии недоступны для %s: %s", source.key, exc)
            return

        posts = wall.get("items") or []
        produced = 0

        for post in posts:
            if produced >= budget:
                return
            post_id = post.get("id")
            comment_count = (post.get("comments") or {}).get("count", 0)
            if not comment_count:
                continue

            try:
                response = self._call(
                    "wall.getComments",
                    owner_id=owner_id,
                    post_id=post_id,
                    count=min(100, budget - produced),
                    extended=1,
                    sort="asc",
                )
            except VKApiError as exc:
                if exc.code == 1051:
                    # Сервисный ключ: метод закрыт для этого типа профиля.
                    self._comments_enabled = False
                    logger.info(
                        "Комментарии недоступны для ключа этого типа (1051) — "
                        "продолжаю сбор без них."
                    )
                    return
                logger.info("wall.getComments: %s", exc)
                continue

            profiles = {str(p.get("id")): p for p in (response.get("profiles") or [])}

            for comment in response.get("items") or []:
                text = str(comment.get("text") or "")
                if not text.strip():
                    continue
                author_id = str(comment.get("from_id") or "")
                author = _profile_name(profiles.get(author_id, {}))

                yield RawItem(
                    platform=self.platform,
                    source_key=source.key,
                    external_id=f"comment:{post_id}:{comment.get('id')}",
                    text=text,
                    kind="comment",
                    url=f"https://vk.com/wall{owner_id}_{post_id}?comment{comment.get('id')}",
                    author=author,
                    author_id=author_id,
                    published_at=_vk_date(comment.get("date")),
                    meta={"backend": "vk_api", "post_id": post_id},
                )
                produced += 1
                if produced >= budget:
                    return


class VKApiError(RuntimeError):
    """Ошибка официального API VK."""

    def __init__(self, method: str, code: int, message: str) -> None:
        super().__init__(f"VK API {method}: [{code}] {message}")
        self.method = method
        self.code = code
        self.message = message


def _profile_name(profile: dict[str, Any]) -> str:
    first = str(profile.get("first_name") or "")
    last = str(profile.get("last_name") or "")
    full = " ".join(part for part in (first, last) if part)
    return full or str(profile.get("name") or "")


def _vk_company(profile: dict[str, Any]) -> str:
    """Компания из профиля VK — место работы (about_info.place.name)."""
    about = profile.get("about_info")
    if not isinstance(about, dict):
        return ""
    place = about.get("place")
    if isinstance(place, dict):
        return str(place.get("name") or "")
    return ""


def _vk_date(value: Any) -> str:
    """Преобразует unix-время VK в ISO-8601."""
    try:
        from datetime import datetime, timezone

        return datetime.fromtimestamp(int(value), tz=timezone.utc).isoformat(timespec="seconds")
    except (TypeError, ValueError, OSError):
        return ""
