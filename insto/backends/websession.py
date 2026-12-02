"""Independent Instagram Web Inspect backend (browser session cookie + public embed)."""

from __future__ import annotations

import asyncio
import html
import json
import random
import re
import time
import urllib.parse
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import httpx

from insto._redact import register_secret
from insto.backends._base import OSINTBackend
from insto.backends._hiker_map import (
    map_comment,
    map_highlight,
    map_highlight_item,
    map_post,
    map_profile,
    map_story,
    map_user,
)
from insto.exceptions import (
    AuthInvalid,
    BackendError,
    Banned,
    PageBudgetExceeded,
    PostNotFound,
    ProfileNotFound,
    ProfilePrivate,
    RateLimited,
    SchemaDrift,
    Transient,
)
from insto.media_quality import pick_best_image_url
from insto.models import (
    Comment,
    Highlight,
    HighlightItem,
    Post,
    Profile,
    Quota,
    Story,
    User,
)
from insto.service.metrics import Metrics, MetricsSnapshot

_IG_APP_ID = "936619743392459"
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_SHORTCODE_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
_EMBED_IMG_RE = re.compile(
    r'<img[^>]+class="[^"]*EmbeddedMediaImage[^"]*"[^>]+src="([^"]+)"',
    re.IGNORECASE,
)
_GQL_DATA_RE = re.compile(r'"gql_data"\s*:\s*(\{.*?"shortcode_media".*?\})\s*,\s*"', re.DOTALL)


def parse_cookie_input(raw: str | None) -> dict[str, str]:
    """Parse either a bare ``sessionid`` value or a full HTTP ``Cookie`` header."""
    if not raw or not raw.strip():
        return {}
    cleaned = raw.strip()
    if cleaned.lower().startswith("cookie:"):
        cleaned = cleaned.split(":", 1)[1].strip()
    if "=" not in cleaned:
        register_secret(cleaned)
        return {"sessionid": cleaned}
    cookies: dict[str, str] = {}
    for part in cleaned.split(";"):
        piece = part.strip()
        if not piece or "=" not in piece:
            continue
        key, val = piece.split("=", 1)
        k = key.strip()
        v = val.strip().strip('"')
        if k and v:
            cookies[k] = v
            if k in {"sessionid", "ds_user_id", "csrftoken"}:
                register_secret(v)
    return cookies


def shortcode_to_pk(shortcode: str) -> str:
    """Convert an Instagram post/reel shortcode to its numeric media PK."""
    code = shortcode.strip().split("?", 1)[0].strip("/")
    media_id = 0
    for ch in code:
        idx = _SHORTCODE_ALPHABET.find(ch)
        if idx < 0:
            raise BackendError(f"invalid Instagram shortcode: {shortcode!r}")
        media_id = (media_id * 64) + idx
    return str(media_id)


def _extract_shortcode_from_ref(ref: str) -> str | None:
    cleaned = ref.strip()
    if cleaned.startswith(("http://", "https://")):
        parsed = urllib.parse.urlparse(cleaned)
        parts = [p for p in parsed.path.split("/") if p]
        for marker in ("p", "reel", "reels", "tv"):
            if marker in parts:
                idx = parts.index(marker)
                if idx + 1 < len(parts):
                    return parts[idx + 1]
        return None
    if cleaned.isdigit():
        return None
    return cleaned.strip("/").rsplit("/", 1)[-1]


def _normalize_gql_user(user: dict[str, Any]) -> dict[str, Any]:
    """Convert GraphQL ``web_profile_info`` user fields to Private-API dict shape."""
    out = dict(user)
    if "pk" not in out and "id" in out:
        out["pk"] = out["id"]
    if "follower_count" not in out and isinstance(out.get("edge_followed_by"), dict):
        out["follower_count"] = out["edge_followed_by"].get("count", 0)
    if "following_count" not in out and isinstance(out.get("edge_follow"), dict):
        out["following_count"] = out["edge_follow"].get("count", 0)
    timeline = out.get("edge_owner_to_timeline_media")
    if "media_count" not in out and isinstance(timeline, dict):
        out["media_count"] = timeline.get("count", 0)
    return out


def _normalize_gql_media(node: dict[str, Any], *, owner: dict[str, Any] | None = None) -> Post:
    """Convert a GraphQL ``shortcode_media`` dict into a ``Post`` DTO."""
    pk = str(node.get("pk") or node.get("id") or "")
    code = str(node.get("shortcode") or node.get("code") or "")
    if not pk or not code:
        raise SchemaDrift("graphql_media", "pk")
    taken_at = int(node.get("taken_at_timestamp") or node.get("taken_at") or 0)
    typename = str(node.get("__typename") or "")
    is_video = bool(node.get("is_video"))

    sidecar = node.get("edge_sidecar_to_children")
    edges = sidecar.get("edges") if isinstance(sidecar, dict) else None
    urls: list[str] = []
    media_type: str = "image"
    if isinstance(edges, list) and edges:
        media_type = "carousel"
        for edge in edges:
            child = edge.get("node") if isinstance(edge, dict) else None
            if not isinstance(child, dict):
                continue
            if child.get("is_video") and child.get("video_url"):
                urls.append(str(child["video_url"]))
            else:
                img = pick_best_image_url(child)
                if img:
                    urls.append(img)
    elif is_video or typename == "GraphVideo" or node.get("video_url"):
        media_type = "video"
        if node.get("video_url"):
            urls = [str(node["video_url"])]
    else:
        img = pick_best_image_url(node)
        if img:
            urls = [img]

    caption = ""
    cap_edges = (node.get("edge_media_to_caption") or {}).get("edges")
    if isinstance(cap_edges, list) and cap_edges:
        first = cap_edges[0]
        if isinstance(first, dict) and isinstance(first.get("node"), dict):
            caption = str(first["node"].get("text") or "")

    like_count = int(
        (node.get("edge_media_preview_like") or {}).get("count")
        or (node.get("edge_liked_by") or {}).get("count")
        or 0
    )
    comment_count = int(
        (node.get("edge_media_to_comment") or {}).get("count")
        or (node.get("edge_media_to_parent_comment") or {}).get("count")
        or 0
    )
    loc = node.get("location") if isinstance(node.get("location"), dict) else None
    u = node.get("owner") if isinstance(node.get("owner"), dict) else owner
    return Post(
        pk=pk,
        code=code,
        taken_at=taken_at,
        media_type=media_type,  # type: ignore[arg-type]
        caption=caption,
        like_count=like_count,
        comment_count=comment_count,
        location_name=str(loc["name"]) if loc and loc.get("name") else None,
        location_pk=str(loc["id"]) if loc and loc.get("id") else None,
        media_urls=urls,
        thumbnail_url=pick_best_image_url(node),
        owner_pk=str(u["id"]) if u and u.get("id") else None,
        owner_username=str(u["username"]) if u and u.get("username") else None,
    )


class WebSessionBackend(OSINTBackend):
    """Direct Instagram Web Inspect backend using browser cookies and/or public embeds."""

    def __init__(
        self,
        *,
        cookie: str | None = None,
        proxy: str | None = None,
        client: httpx.AsyncClient | None = None,
        min_delay: float = 0.6,
        max_pages: int = 200,
    ) -> None:
        self._cookies = parse_cookie_input(cookie)
        self._proxy = proxy
        self._min_delay = max(0.0, min_delay)
        self._max_pages = max_pages
        self._rate_lock = asyncio.Lock()
        self._last_req_ts = 0.0
        self._metrics = Metrics()
        self._last_error: BaseException | None = None
        self._drift_count = 0
        self._pk_by_username: dict[str, str] = {}
        self._username_by_pk: dict[str, str] = {}

        headers = {
            "User-Agent": _USER_AGENT,
            "Accept": "*/*",
            "Accept-Language": "en-US,en;q=0.9",
            "X-IG-App-ID": _IG_APP_ID,
            "X-Requested-With": "XMLHttpRequest",
            "Referer": "https://www.instagram.com/",
        }
        if "csrftoken" in self._cookies:
            headers["X-CSRFToken"] = self._cookies["csrftoken"]

        self._owns_client = client is None
        if client is not None:
            self._client = client
        else:
            kwargs: dict[str, Any] = {
                "base_url": "https://www.instagram.com",
                "headers": headers,
                "cookies": self._cookies,
                "timeout": 15.0,
                "follow_redirects": False,
            }
            if proxy:
                kwargs["proxy"] = proxy
            self._client = httpx.AsyncClient(**kwargs)

    @property
    def has_session(self) -> bool:
        return bool(self._cookies.get("sessionid"))

    def _require_session(self, feature: str) -> None:
        if not self.has_session:
            raise AuthInvalid(
                f"WebSession {feature} نیاز به کوکی sessionid مرورگر دارد (در تنظیمات ثبت کنید)."
            )

    async def _pace(self) -> None:
        if self._min_delay <= 0:
            return
        async with self._rate_lock:
            now = time.monotonic()
            wait = (self._last_req_ts + self._min_delay) - now
            if wait > 0:
                await asyncio.sleep(wait + random.uniform(0.05, 0.25))
            self._last_req_ts = time.monotonic()

    async def _get_json(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        not_found_exc: Callable[[], BackendError] | None = None,
    ) -> dict[str, Any]:
        await self._pace()
        start = time.monotonic()
        try:
            resp = await self._client.get(path, params=params)
        except httpx.RequestError as exc:
            err: BackendError = Transient(f"Instagram web network error: {exc}")
            self._metrics.record((time.monotonic() - start) * 1000.0, error=err)
            self._last_error = err
            raise err from exc

        elapsed = (time.monotonic() - start) * 1000.0
        if resp.status_code == 404:
            self._metrics.record(elapsed, error=None)
            err = not_found_exc() if not_found_exc else BackendError("not found on Instagram web")
            self._last_error = err
            raise err
        if resp.status_code == 429:
            retry_after = float(resp.headers.get("retry-after") or 60.0)
            err = RateLimited(retry_after=retry_after)
            self._metrics.record(elapsed, error=err)
            self._last_error = err
            raise err
        if resp.status_code in (301, 302, 401):
            err = AuthInvalid("سشن مرورگر منقضی شده یا نیاز به ورود به اینستاگرام دارد.")
            self._metrics.record(elapsed, error=err)
            self._last_error = err
            raise err
        if resp.status_code == 403:
            body_l = resp.text.lower()
            if "challenge" in body_l or "checkpoint" in body_l:
                err = Banned(
                    "اینستاگرام چالش امنیتی (Challenge) درخواست کرده است؛ در مرورگر تایید کنید."
                )
            else:
                err = AuthInvalid("دسترسی وب اینستاگرام رد شد (کوکی sessionid را بررسی کنید).")
            self._metrics.record(elapsed, error=err)
            self._last_error = err
            raise err
        if resp.status_code >= 500:
            err = Transient(f"Instagram web HTTP {resp.status_code}")
            self._metrics.record(elapsed, error=err)
            self._last_error = err
            raise err
        if resp.status_code >= 400:
            err = BackendError(f"Instagram web HTTP {resp.status_code}")
            self._metrics.record(elapsed, error=err)
            self._last_error = err
            raise err

        try:
            data = resp.json()
        except ValueError as exc:
            drift = SchemaDrift(path, "json")
            self._drift_count += 1
            self._metrics.record(elapsed, error=drift)
            self._last_error = drift
            raise drift from exc

        if not isinstance(data, dict):
            drift = SchemaDrift(path, "dict")
            self._drift_count += 1
            self._metrics.record(elapsed, error=drift)
            self._last_error = drift
            raise drift

        if data.get("message") == "challenge_required":
            err = Banned(
                "اینستاگرام چالش امنیتی (Challenge) درخواست کرده است؛ در مرورگر تایید کنید."
            )
            self._metrics.record(elapsed, error=err)
            self._last_error = err
            raise err

        self._metrics.record(elapsed, error=None)
        return data

    def _cache_identity(self, pk: str, username: str) -> None:
        self._pk_by_username[username.lower()] = pk
        self._username_by_pk[pk] = username

    async def _web_profile_info(self, username: str) -> dict[str, Any]:
        payload = await self._get_json(
            "/api/v1/users/web_profile_info/",
            params={"username": username},
            not_found_exc=lambda: ProfileNotFound(username),
        )
        user = (payload.get("data") or {}).get("user")
        if not isinstance(user, dict):
            raise ProfileNotFound(username)
        norm = _normalize_gql_user(user)
        if norm.get("pk") and norm.get("username"):
            self._cache_identity(str(norm["pk"]), str(norm["username"]))
        return norm

    async def resolve_target(self, username: str) -> str:
        clean = username.lstrip("@").strip()
        cached = self._pk_by_username.get(clean.lower())
        if cached:
            return cached
        user = await self._web_profile_info(clean)
        return str(user["pk"])

    async def get_profile_by_username(self, username: str) -> Profile:
        user = await self._web_profile_info(username.lstrip("@").strip())
        return map_profile(user)

    async def get_profile(self, pk: str) -> Profile:
        self._require_session("profile_by_id")
        payload = await self._get_json(
            f"/api/v1/users/{pk}/info/",
            not_found_exc=lambda: ProfileNotFound(pk),
        )
        user = payload.get("user") if isinstance(payload.get("user"), dict) else payload
        if not isinstance(user, dict):
            raise ProfileNotFound(pk)
        if user.get("pk") and user.get("username"):
            self._cache_identity(str(user["pk"]), str(user["username"]))
        return map_profile(user)

    async def get_user_about(self, pk: str) -> dict[str, Any]:
        uname = self._username_by_pk.get(pk)
        if not uname:
            return {}
        try:
            user = await self._web_profile_info(uname)
        except BackendError:
            return {}
        return {
            "pk": str(user.get("pk") or pk),
            "username": str(user.get("username") or uname),
            "country": user.get("country"),
            "is_verified": bool(user.get("is_verified")),
            "is_business": bool(user.get("is_business_account") or user.get("is_business")),
        }

    async def _iter_v1_items(
        self,
        path: str,
        *,
        items_key: str,
        cursor_param: str,
        cursor_key: str,
        mapper: Callable[[dict[str, Any]], Any],
        limit: int | None,
        extra_params: dict[str, Any] | None = None,
        not_found_exc: Callable[[], BackendError] | None = None,
    ) -> AsyncIterator[Any]:
        if limit is not None and limit <= 0:
            limit = None
        cursor: str | None = None
        yielded = 0
        for _ in range(self._max_pages):
            params = dict(extra_params or {})
            if cursor:
                params[cursor_param] = cursor
            payload = await self._get_json(path, params=params, not_found_exc=not_found_exc)
            items = payload.get(items_key) or []
            if not isinstance(items, list):
                break
            for raw in items:
                if not isinstance(raw, dict):
                    continue
                yield mapper(raw)
                yielded += 1
                if limit is not None and yielded >= limit:
                    return
            next_c = payload.get(cursor_key)
            if not next_c or not payload.get("more_available", True):
                return
            cursor = str(next_c)
        raise PageBudgetExceeded(path, self._max_pages)

    async def iter_user_posts(self, pk: str, *, limit: int | None = None) -> AsyncIterator[Post]:
        if self.has_session:
            async for item in self._iter_v1_items(
                f"/api/v1/feed/user/{pk}/",
                items_key="items",
                cursor_param="max_id",
                cursor_key="next_max_id",
                mapper=map_post,
                limit=limit,
                extra_params={"count": 12},
                not_found_exc=lambda: ProfileNotFound(pk),
            ):
                yield item
            return
        uname = self._username_by_pk.get(pk)
        if not uname:
            self._require_session("iter_user_posts")
            return
        user = await self._web_profile_info(uname)
        if user.get("is_private"):
            raise ProfilePrivate(uname)
        edges = (user.get("edge_owner_to_timeline_media") or {}).get("edges") or []
        yielded = 0
        for edge in edges:
            node = edge.get("node") if isinstance(edge, dict) else None
            if not isinstance(node, dict):
                continue
            yield _normalize_gql_media(node, owner=user)
            yielded += 1
            if limit is not None and yielded >= limit:
                return

    async def iter_user_followers(
        self, pk: str, *, limit: int | None = None
    ) -> AsyncIterator[User]:
        self._require_session("followers")
        async for u in self._iter_v1_items(
            f"/api/v1/friendships/{pk}/followers/",
            items_key="users",
            cursor_param="max_id",
            cursor_key="next_max_id",
            mapper=map_user,
            limit=limit,
            extra_params={"count": 50},
            not_found_exc=lambda: ProfileNotFound(pk),
        ):
            yield u

    async def iter_user_following(
        self, pk: str, *, limit: int | None = None
    ) -> AsyncIterator[User]:
        self._require_session("following")
        async for u in self._iter_v1_items(
            f"/api/v1/friendships/{pk}/following/",
            items_key="users",
            cursor_param="max_id",
            cursor_key="next_max_id",
            mapper=map_user,
            limit=limit,
            extra_params={"count": 50},
            not_found_exc=lambda: ProfileNotFound(pk),
        ):
            yield u

    async def iter_user_tagged(self, pk: str, *, limit: int | None = None) -> AsyncIterator[Post]:
        self._require_session("tagged")
        async for p in self._iter_v1_items(
            f"/api/v1/usertags/{pk}/feed/",
            items_key="items",
            cursor_param="max_id",
            cursor_key="next_max_id",
            mapper=map_post,
            limit=limit,
            not_found_exc=lambda: ProfileNotFound(pk),
        ):
            yield p

    async def iter_user_highlights(
        self, pk: str, *, limit: int | None = None
    ) -> AsyncIterator[Highlight]:
        self._require_session("highlights")
        payload = await self._get_json(
            f"/api/v1/highlights/{pk}/highlights_tray/",
            not_found_exc=lambda: ProfileNotFound(pk),
        )
        tray = payload.get("tray") or []
        for idx, raw in enumerate(tray):
            if not isinstance(raw, dict):
                continue
            yield map_highlight(raw)
            if limit is not None and limit > 0 and idx + 1 >= limit:
                return

    async def iter_highlight_items(
        self, highlight_id: str, *, limit: int | None = None
    ) -> AsyncIterator[HighlightItem]:
        self._require_session("highlight_items")
        payload = await self._get_json(
            "/api/v1/feed/reels_media/",
            params={"reel_ids": highlight_id},
            not_found_exc=lambda: PostNotFound(highlight_id),
        )
        reels = payload.get("reels") or {}
        reel = reels.get(highlight_id) if isinstance(reels, dict) else None
        if not isinstance(reel, dict):
            medias = payload.get("reels_media") or []
            reel = medias[0] if medias and isinstance(medias[0], dict) else {}
        items = reel.get("items") or []
        for idx, raw in enumerate(items):
            if not isinstance(raw, dict):
                continue
            yield map_highlight_item(raw, highlight_pk=highlight_id)
            if limit is not None and limit > 0 and idx + 1 >= limit:
                return

    async def iter_post_comments(
        self, media_pk: str, *, limit: int | None = None
    ) -> AsyncIterator[Comment]:
        self._require_session("comments")
        async for c in self._iter_v1_items(
            f"/api/v1/media/{media_pk}/comments/",
            items_key="comments",
            cursor_param="min_id",
            cursor_key="next_min_id",
            mapper=lambda raw: map_comment(raw, media_pk=media_pk),
            limit=limit,
            not_found_exc=lambda: PostNotFound(media_pk),
        ):
            yield c

    async def iter_post_likers(
        self, media_pk: str, *, limit: int | None = None
    ) -> AsyncIterator[User]:
        self._require_session("likers")
        payload = await self._get_json(
            f"/api/v1/media/{media_pk}/likers/",
            not_found_exc=lambda: PostNotFound(media_pk),
        )
        for idx, raw in enumerate(payload.get("users") or []):
            if not isinstance(raw, dict):
                continue
            yield map_user(raw)
            if limit is not None and limit > 0 and idx + 1 >= limit:
                return

    async def iter_user_stories(self, pk: str, *, limit: int | None = None) -> AsyncIterator[Story]:
        self._require_session("stories")
        payload = await self._get_json(
            "/api/v1/feed/reels_media/",
            params={"reel_ids": pk},
            not_found_exc=lambda: ProfileNotFound(pk),
        )
        reels = payload.get("reels") or {}
        reel = reels.get(str(pk)) if isinstance(reels, dict) else None
        if not isinstance(reel, dict):
            medias = payload.get("reels_media") or []
            reel = medias[0] if medias and isinstance(medias[0], dict) else {}
        items = reel.get("items") or []
        for idx, raw in enumerate(items):
            if not isinstance(raw, dict):
                continue
            yield map_story(raw)
            if limit is not None and limit > 0 and idx + 1 >= limit:
                return

    async def get_suggested(self, pk: str) -> list[User]:
        self._require_session("suggested")
        payload = await self._get_json(
            "/api/v1/discover/chaining/",
            params={"target_id": pk},
        )
        return [map_user(u) for u in (payload.get("users") or []) if isinstance(u, dict)]

    async def iter_hashtag_posts(
        self, tag: str, *, limit: int | None = None
    ) -> AsyncIterator[Post]:
        self._require_session("hashtag_posts")
        cleaned = tag.lstrip("#")
        payload = await self._get_json(f"/api/v1/tags/{cleaned}/sections/")
        yielded = 0
        for section in payload.get("sections") or []:
            medias = (section.get("layout_content") or {}).get("medias") or []
            for entry in medias:
                raw = entry.get("media") if isinstance(entry, dict) else None
                if not isinstance(raw, dict):
                    continue
                yield map_post(raw)
                yielded += 1
                if limit is not None and limit > 0 and yielded >= limit:
                    return

    async def iter_search_users(
        self, query: str, *, limit: int | None = None
    ) -> AsyncIterator[User]:
        self._require_session("search_users")
        payload = await self._get_json(
            "/api/v1/web/search/topsearch/",
            params={"query": query},
        )
        yielded = 0
        for entry in payload.get("users") or []:
            u = entry.get("user") if isinstance(entry, dict) else None
            if not isinstance(u, dict):
                continue
            yield map_user(u)
            yielded += 1
            if limit is not None and limit > 0 and yielded >= limit:
                return

    async def get_post_v2(self, pk: str) -> Post:
        self._require_session("media_info")
        payload = await self._get_json(
            f"/api/v1/media/{pk}/info/",
            not_found_exc=lambda: PostNotFound(pk),
        )
        items = payload.get("items") or []
        if not items or not isinstance(items[0], dict):
            raise PostNotFound(pk)
        return map_post(items[0])

    async def _fetch_embed_post(self, code: str) -> Post:
        await self._pace()
        resp = await self._client.get(f"/p/{code}/embed/captioned/")
        if resp.status_code == 404:
            raise PostNotFound(code)
        if resp.status_code != 200:
            raise BackendError(f"embed lookup failed: HTTP {resp.status_code}")
        body = resp.text
        m_gql = _GQL_DATA_RE.search(body)
        if m_gql:
            try:
                gql_obj = json.loads(m_gql.group(1))
                sc_media = gql_obj.get("shortcode_media")
                if isinstance(sc_media, dict):
                    return _normalize_gql_media(sc_media)
            except Exception:
                pass
        m_img = _EMBED_IMG_RE.search(body)
        if m_img:
            url = html.unescape(m_img.group(1))
            return Post(
                pk=shortcode_to_pk(code),
                code=code,
                taken_at=0,
                media_type="image",
                media_urls=[url],
                thumbnail_url=url,
            )
        raise PostNotFound(code)

    async def get_post_by_ref(self, ref: str) -> Post:
        cleaned = ref.strip()
        if cleaned.isdigit():
            return await self.get_post_v2(cleaned)
        code = _extract_shortcode_from_ref(cleaned)
        if not code:
            raise PostNotFound(ref)
        if self.has_session:
            pk = shortcode_to_pk(code)
            return await self.get_post_v2(pk)
        return await self._fetch_embed_post(code)

    def get_quota(self) -> Quota:
        return Quota.unknown()

    def get_last_error(self) -> BaseException | None:
        return self._last_error

    def get_schema_drift_count(self) -> int:
        return self._drift_count

    def get_metrics(self) -> MetricsSnapshot:
        return self._metrics.snapshot()

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()


# Ensure Awaitable typing remains unused-free if needed later
_: type[Awaitable[Any]] | None = None
