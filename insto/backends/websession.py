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
_ASBD_ID = "129477"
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
_LSD_RE = re.compile(r'"LSD",\[\],\{"token":"([^"]+)"')
_DTSG_RE = re.compile(r'"DTSGInitialData",\[\],\{"token":"([^"]+)"')
_JS_URL_RE = re.compile(r'"(https:\\?/\\?/static\.cdninstagram\.com\\?/rsrc\.php[^"]+)"')
_RELAY_OP_RE = re.compile(
    r'__d\("([^"]+)_instagramRelayOperation",\[\],\(function\([^)]*\)\{a\.exports="(\d+)"\}'
)

_DEFAULT_DOC_IDS: dict[str, str] = {
    "PolarisProfilePageContentQuery": "29609640381972919",
    "PolarisProfilePostsTabContentQuery_connection": "29278134091844047",
    "PolarisStoriesV3ReelPageStandaloneQuery": "39989351314045574",
    "ProfileStoryHighlightsTrayContentQuery_connection": "38168009559465141",
    "PolarisPostRootQuery": "40999294096328372",
    "PolarisAPITopsearchQuery": "40560838120170065",
}
_RELAY_OP_CACHE: dict[str, str] = dict(_DEFAULT_DOC_IDS)
_PROFILE_PV_FLAGS: dict[str, bool] = {
    "__relay_internal__pv__PolarisCannesGuardianExperienceEnabledrelayprovider": False,
    "__relay_internal__pv__PolarisCASB976ProfileEnabledrelayprovider": False,
    "__relay_internal__pv__PolarisProfileInformTreatmentBannerEnabledrelayprovider": False,
    "__relay_internal__pv__PolarisWebSchoolsEnabledrelayprovider": False,
    "__relay_internal__pv__PolarisProfileRingsGradientEnabledrelayprovider": False,
    "__relay_internal__pv__PolarisDSA16EntrypointEnabledrelayprovider": False,
    "__relay_internal__pv__PolarisRepostsConsumptionEnabledrelayprovider": False,
    "__relay_internal__pv__PolarisShortDramaEnabledrelayprovider": False,
}
_POSTS_PV_FLAGS: dict[str, bool] = {
    "__relay_internal__pv__PolarisMultiCaptionCarouselEnabledrelayprovider": False,
    "__relay_internal__pv__PolarisShortDramaEnabledrelayprovider": False,
    "__relay_internal__pv__PolarisSEOIsCrawlerrelayprovider": False,
    "__relay_internal__pv__PolarisProductTagIndicatorEnabledrelayprovider": False,
    "__relay_internal__pv__PolarisThreadsStyleCommentsEnabledrelayprovider": False,
    "__relay_internal__pv__PolarisReelsRecoDebugOverlayEnabledrelayprovider": False,
}
_POST_ROOT_PV_FLAGS: dict[str, bool] = {
    "__relay_internal__pv__PolarisDSA16EntrypointEnabledrelayprovider": False,
    "__relay_internal__pv__PolarisAdDebugToolEnabledrelayprovider": False,
    "__relay_internal__pv__PolarisShortDramaEnabledrelayprovider": False,
    "__relay_internal__pv__PolarisProductTagIndicatorEnabledrelayprovider": False,
    "__relay_internal__pv__PolarisThreadsStyleCommentsEnabledrelayprovider": False,
    "__relay_internal__pv__PolarisMultiCaptionCarouselEnabledrelayprovider": False,
}


def _derive_ds_user_id(sessionid: str) -> str | None:
    if "%3a" in sessionid.lower():
        prefix = sessionid.split("%", 1)[0]
        return prefix if prefix.isdigit() else None
    if ":" in sessionid:
        prefix = sessionid.split(":", 1)[0]
        return prefix if prefix.isdigit() else None
    return None


def _ensure_pk(raw: dict[str, Any], *, strip_prefix: str = "") -> dict[str, Any]:
    out = dict(raw)
    if "pk" not in out or out["pk"] is None:
        raw_id = str(out.get("id") or "")
        if strip_prefix and raw_id.startswith(strip_prefix):
            raw_id = raw_id[len(strip_prefix) :]
        out["pk"] = raw_id.split("_", 1)[0] if "_" in raw_id else raw_id
    return out


def parse_cookie_input(raw: str | None) -> dict[str, str]:
    """Parse either a bare ``sessionid`` value or a full HTTP ``Cookie`` header."""
    if not raw or not raw.strip():
        return {}
    cleaned = raw.strip()
    if cleaned.lower().startswith("cookie:"):
        cleaned = cleaned.split(":", 1)[1].strip()
    if "=" not in cleaned:
        register_secret(cleaned)
        cookies = {"sessionid": cleaned}
        uid = _derive_ds_user_id(cleaned)
        if uid:
            cookies["ds_user_id"] = uid
            register_secret(uid)
        return cookies
    cookies = {}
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
    if "sessionid" in cookies and "ds_user_id" not in cookies:
        uid = _derive_ds_user_id(cookies["sessionid"])
        if uid:
            cookies["ds_user_id"] = uid
            register_secret(uid)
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


def _extract_story_ref(ref: str) -> tuple[str, str | None] | None:
    cleaned = ref.strip()
    if not cleaned.startswith(("http://", "https://")):
        return None
    parts = [p for p in urllib.parse.urlparse(cleaned).path.split("/") if p]
    if "stories" not in parts:
        return None
    idx = parts.index("stories")
    if idx + 1 >= len(parts):
        return None
    username = parts[idx + 1]
    if username == "highlights" and idx + 2 < len(parts):
        return None
    story_pk = parts[idx + 2] if idx + 2 < len(parts) and parts[idx + 2].isdigit() else None
    return username, story_pk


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
        self._ctx_lock = asyncio.Lock()
        self._ctx_ready = False
        self._prefer_graphql = False
        self._lsd = ""
        self._fb_dtsg = ""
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
            "Origin": "https://www.instagram.com",
            "Referer": "https://www.instagram.com/",
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-Mode": "cors",
            "X-IG-App-ID": _IG_APP_ID,
            "X-ASBD-ID": _ASBD_ID,
            "X-Requested-With": "XMLHttpRequest",
        }
        if "csrftoken" in self._cookies:
            headers["X-CSRFToken"] = self._cookies["csrftoken"]
        if self._cookies:
            headers["Cookie"] = self._cookie_header()

        self._owns_client = client is None
        if client is not None:
            self._client = client
        else:
            kwargs: dict[str, Any] = {
                "base_url": "https://www.instagram.com",
                "headers": headers,
                "timeout": 20.0,
                "follow_redirects": False,
            }
            if proxy:
                kwargs["proxy"] = proxy
            self._client = httpx.AsyncClient(**kwargs)

    def _cookie_header(self) -> str:
        return "; ".join(f"{k}={v}" for k, v in self._cookies.items())

    def _sync_client_auth_headers(self) -> None:
        if not self._owns_client:
            return
        if self._cookies:
            self._client.headers["Cookie"] = self._cookie_header()
        if self._cookies.get("csrftoken"):
            self._client.headers["X-CSRFToken"] = self._cookies["csrftoken"]
        if self._lsd:
            self._client.headers["X-FB-LSD"] = self._lsd

    async def _ensure_web_context(self, *, force_refresh_ops: bool = False) -> None:
        if not self._owns_client or not self.has_session:
            return
        if self._ctx_ready and not force_refresh_ops:
            return
        async with self._ctx_lock:
            if self._ctx_ready and not force_refresh_ops:
                return
            html_headers = {
                "User-Agent": _USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            }
            try:
                if not self._cookies.get("csrftoken"):
                    r0 = await self._client.get("/", headers=html_headers)
                    for k in ("csrftoken", "mid"):
                        if r0.cookies.get(k):
                            self._cookies[k] = r0.cookies[k]
                if self._cookies:
                    html_headers["Cookie"] = self._cookie_header()
                r1 = await self._client.get("/instagram/", headers=html_headers)
                for k in ("csrftoken", "mid"):
                    if r1.cookies.get(k):
                        self._cookies[k] = r1.cookies[k]
                if r1.status_code == 200:
                    txt = r1.text
                    m_lsd = _LSD_RE.search(txt)
                    if m_lsd:
                        self._lsd = m_lsd.group(1)
                    m_dtsg = _DTSG_RE.search(txt)
                    if m_dtsg:
                        self._fb_dtsg = m_dtsg.group(1)
                    if force_refresh_ops or not all(
                        k in _RELAY_OP_CACHE for k in _DEFAULT_DOC_IDS
                    ):
                        await self._refresh_relay_ops_from_html(txt)
                self._sync_client_auth_headers()
                self._ctx_ready = True
            except httpx.RequestError:
                # Best-effort bootstrap; caller handles transport errors cleanly.
                pass

    async def _refresh_relay_ops_from_html(self, html_text: str) -> None:
        js_urls = sorted(
            {m.replace("\\/", "/") for m in _JS_URL_RE.findall(html_text) if ".js" in m}
        )
        if not js_urls:
            return
        sem = asyncio.Semaphore(20)
        js_hdr = {"User-Agent": _USER_AGENT, "Accept": "*/*"}

        async def _scan(url: str) -> None:
            async with sem:
                try:
                    resp = await self._client.get(url, headers=js_hdr)
                except httpx.RequestError:
                    return
                if resp.status_code != 200:
                    return
                for name, qid in _RELAY_OP_RE.findall(resp.text):
                    _RELAY_OP_CACHE[name] = qid

        await asyncio.gather(*(_scan(u) for u in js_urls[:480]))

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

    def _parse_json_response(
        self,
        resp: httpx.Response,
        endpoint: str,
        elapsed: float,
        not_found_exc: Callable[[], BackendError] | None,
    ) -> dict[str, Any]:
        if resp.status_code == 404:
            self._metrics.record(elapsed, error=None)
            err: BackendError = (
                not_found_exc() if not_found_exc else BackendError("not found on Instagram web")
            )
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
            drift = SchemaDrift(endpoint, "json")
            self._drift_count += 1
            self._metrics.record(elapsed, error=drift)
            self._last_error = drift
            raise drift from exc

        if not isinstance(data, dict):
            drift = SchemaDrift(endpoint, "dict")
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

    async def _get_json(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        not_found_exc: Callable[[], BackendError] | None = None,
    ) -> dict[str, Any]:
        if self.has_session:
            await self._ensure_web_context()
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
        return self._parse_json_response(resp, path, elapsed, not_found_exc)

    async def _post_graphql(
        self,
        friendly_name: str,
        variables: dict[str, Any],
        *,
        not_found_exc: Callable[[], BackendError] | None = None,
    ) -> dict[str, Any]:
        await self._ensure_web_context()
        for attempt in range(2):
            doc_id = _RELAY_OP_CACHE.get(friendly_name) or _DEFAULT_DOC_IDS.get(friendly_name)
            if not doc_id:
                await self._ensure_web_context(force_refresh_ops=True)
                doc_id = _RELAY_OP_CACHE.get(friendly_name)
            if not doc_id:
                raise SchemaDrift(f"graphql:{friendly_name}", "doc_id")
            await self._pace()
            start = time.monotonic()
            form = {
                "fb_dtsg": self._fb_dtsg,
                "lsd": self._lsd,
                "fb_api_caller_class": "RelayModern",
                "fb_api_req_friendly_name": friendly_name,
                "variables": json.dumps(variables),
                "doc_id": doc_id,
            }
            try:
                resp = await self._client.post(
                    "/api/graphql",
                    data=form,
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
            except httpx.RequestError as exc:
                err: BackendError = Transient(f"Instagram graphql network error: {exc}")
                self._metrics.record((time.monotonic() - start) * 1000.0, error=err)
                self._last_error = err
                raise err from exc

            elapsed = (time.monotonic() - start) * 1000.0
            payload = self._parse_json_response(
                resp, f"/api/graphql:{friendly_name}", elapsed, not_found_exc
            )
            errors = payload.get("errors")
            if isinstance(errors, list) and errors:
                msg = str(errors[0].get("message") or "")
                if attempt == 0 and "document with id" in msg.lower():
                    await self._ensure_web_context(force_refresh_ops=True)
                    continue
                if "rate limit" in msg.lower():
                    raise RateLimited(retry_after=60.0)
                if payload.get("data") is None:
                    raise BackendError(f"Instagram GraphQL error ({friendly_name}): {msg}")
            data = payload.get("data")
            if not isinstance(data, dict):
                raise SchemaDrift(f"graphql:{friendly_name}", "data")
            return data
        raise SchemaDrift(f"graphql:{friendly_name}", "doc_id")

    def _cache_identity(self, pk: str, username: str) -> None:
        self._pk_by_username[username.lower()] = pk
        self._username_by_pk[pk] = username

    async def _gql_profile_by_pk(self, pk: str) -> dict[str, Any]:
        variables: dict[str, Any] = {
            "id": str(pk),
            "enable_integrity_filters": True,
            "render_surface": "PROFILE",
            **_PROFILE_PV_FLAGS,
        }
        data = await self._post_graphql(
            "PolarisProfilePageContentQuery",
            variables,
            not_found_exc=lambda: ProfileNotFound(pk),
        )
        user = data.get("user")
        if not isinstance(user, dict) or not user.get("username"):
            raise ProfileNotFound(pk)
        norm = _normalize_gql_user(user)
        self._cache_identity(str(norm.get("pk") or pk), str(norm["username"]))
        return norm

    async def _gql_resolve_pk(self, username: str) -> str:
        clean = username.lstrip("@").strip()
        cached = self._pk_by_username.get(clean.lower())
        if cached:
            return cached
        data = await self._post_graphql(
            "PolarisAPITopsearchQuery",
            {"data": {"query": clean, "context": "blended"}},
        )
        conn = data.get("xdt_api__v1__fbsearch__topsearch_connection") or {}
        for entry in conn.get("users") or []:
            u = entry.get("user") if isinstance(entry, dict) else None
            if isinstance(u, dict) and str(u.get("username") or "").lower() == clean.lower():
                pk = str(u.get("pk") or u.get("id") or "")
                if pk:
                    self._cache_identity(pk, str(u["username"]))
                    return pk
        # Fallback: first edge of user's timeline connection gives owner_id / user.pk
        post_conn = await self._gql_posts_page(clean, after=None, count=1)
        for edge in post_conn.get("edges") or []:
            node = edge.get("node") if isinstance(edge, dict) else None
            if isinstance(node, dict):
                raw_owner = node.get("user")
                owner: dict[str, Any] = raw_owner if isinstance(raw_owner, dict) else {}
                pk = str(owner.get("pk") or node.get("owner_id") or "")
                if pk:
                    self._cache_identity(pk, str(owner.get("username") or clean))
                    return pk
        raise ProfileNotFound(clean)

    async def _gql_profile_by_username(self, username: str) -> dict[str, Any]:
        pk = await self._gql_resolve_pk(username)
        return await self._gql_profile_by_pk(pk)

    async def _gql_posts_page(
        self, username: str, *, after: str | None, count: int
    ) -> dict[str, Any]:
        variables: dict[str, Any] = {
            "username": username,
            "data": {
                "count": count,
                "include_feed_media_info": True,
                "include_relationship_info": True,
                "latest_besties_reel_media": True,
                "latest_reel_media": True,
            },
            "after": after,
            "before": None,
            "first": count,
            "last": None,
            "include_multi_captions": False,
            **_POSTS_PV_FLAGS,
        }
        data = await self._post_graphql(
            "PolarisProfilePostsTabContentQuery_connection",
            variables,
            not_found_exc=lambda: ProfileNotFound(username),
        )
        conn = data.get("xdt_api__v1__feed__user_timeline_graphql_connection")
        if not isinstance(conn, dict):
            return {"edges": [], "page_info": {}}
        return conn

    async def _web_profile_info(self, username: str) -> dict[str, Any]:
        if self._prefer_graphql and self.has_session:
            return await self._gql_profile_by_username(username)
        try:
            payload = await self._get_json(
                "/api/v1/users/web_profile_info/",
                params={"username": username},
                not_found_exc=lambda: ProfileNotFound(username),
            )
        except (RateLimited, Transient, BackendError, SchemaDrift) as exc:
            if isinstance(exc, (AuthInvalid, Banned, ProfileNotFound)) or not self.has_session:
                raise
            self._prefer_graphql = True
            return await self._gql_profile_by_username(username)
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
        if self._prefer_graphql:
            return map_profile(await self._gql_profile_by_pk(pk))
        try:
            payload = await self._get_json(
                f"/api/v1/users/{pk}/info/",
                not_found_exc=lambda: ProfileNotFound(pk),
            )
        except (RateLimited, Transient, BackendError, SchemaDrift) as exc:
            if isinstance(exc, (AuthInvalid, Banned, ProfileNotFound)):
                raise
            self._prefer_graphql = True
            return map_profile(await self._gql_profile_by_pk(pk))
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

    async def _iter_gql_posts(self, pk: str, *, limit: int | None) -> AsyncIterator[Post]:
        uname = self._username_by_pk.get(pk)
        if not uname:
            prof = await self._gql_profile_by_pk(pk)
            uname = str(prof["username"])
        target = None if (limit is not None and limit <= 0) else limit
        cursor: str | None = None
        yielded = 0
        for _ in range(self._max_pages):
            conn = await self._gql_posts_page(uname, after=cursor, count=12)
            edges = conn.get("edges") or []
            if not edges and cursor is None:
                return
            for edge in edges:
                node = edge.get("node") if isinstance(edge, dict) else None
                if not isinstance(node, dict):
                    continue
                yield map_post(_ensure_pk(node))
                yielded += 1
                if target is not None and yielded >= target:
                    return
            page_info = conn.get("page_info") or {}
            if not page_info.get("has_next_page") or not page_info.get("end_cursor"):
                return
            cursor = str(page_info["end_cursor"])
        raise PageBudgetExceeded("PolarisProfilePostsTabContentQuery_connection", self._max_pages)

    async def iter_user_posts(self, pk: str, *, limit: int | None = None) -> AsyncIterator[Post]:
        if self.has_session:
            if not self._prefer_graphql:
                yielded_any = False
                try:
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
                        yielded_any = True
                        yield item
                    return
                except (RateLimited, Transient, AuthInvalid, BackendError, SchemaDrift) as exc:
                    if yielded_any or isinstance(exc, Banned):
                        raise
                    self._prefer_graphql = True
            async for item in self._iter_gql_posts(pk, limit=limit):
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
            if limit is not None and limit > 0 and yielded >= limit:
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

    async def _gql_reels_items(
        self, reel_id: str, *, is_highlight: bool
    ) -> list[dict[str, Any]]:
        data = await self._post_graphql(
            "PolarisStoriesV3ReelPageStandaloneQuery",
            {
                "is_highlight": is_highlight,
                "media_id": None,
                "reel_ids_arr": [reel_id],
                "__relay_internal__pv__PolarisCommunityNoteStoriesLabelEnabledrelayprovider": False,
            },
        )
        reels_media = (data.get("xdt_api__v1__feed__reels_media") or {}).get("reels_media") or []
        if not reels_media or not isinstance(reels_media[0], dict):
            return []
        items = reels_media[0].get("items") or []
        return [_ensure_pk(it) for it in items if isinstance(it, dict)]

    async def iter_user_highlights(
        self, pk: str, *, limit: int | None = None
    ) -> AsyncIterator[Highlight]:
        self._require_session("highlights")
        tray: list[dict[str, Any]] = []
        used_gql = self._prefer_graphql
        if not used_gql:
            try:
                payload = await self._get_json(
                    f"/api/v1/highlights/{pk}/highlights_tray/",
                    not_found_exc=lambda: ProfileNotFound(pk),
                )
                tray = [r for r in (payload.get("tray") or []) if isinstance(r, dict)]
            except (RateLimited, Transient, AuthInvalid, BackendError, SchemaDrift) as exc:
                if isinstance(exc, Banned):
                    raise
                used_gql = True
                self._prefer_graphql = True
        if used_gql:
            data = await self._post_graphql(
                "ProfileStoryHighlightsTrayContentQuery_connection",
                {"user_id": str(pk)},
                not_found_exc=lambda: ProfileNotFound(pk),
            )
            edges = (data.get("highlights") or {}).get("edges") or []
            for edge in edges:
                node = edge.get("node") if isinstance(edge, dict) else None
                if isinstance(node, dict):
                    tray.append(_ensure_pk(node, strip_prefix="highlight:"))
        for idx, raw in enumerate(tray):
            yield map_highlight(_ensure_pk(raw, strip_prefix="highlight:"))
            if limit is not None and limit > 0 and idx + 1 >= limit:
                return

    async def iter_highlight_items(
        self, highlight_id: str, *, limit: int | None = None
    ) -> AsyncIterator[HighlightItem]:
        self._require_session("highlight_items")
        rid = (
            highlight_id
            if str(highlight_id).startswith("highlight:")
            else f"highlight:{highlight_id}"
        )
        items: list[dict[str, Any]] = []
        used_gql = self._prefer_graphql
        if not used_gql:
            try:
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
                items = [r for r in (reel.get("items") or []) if isinstance(r, dict)]
            except (RateLimited, Transient, AuthInvalid, BackendError, SchemaDrift) as exc:
                if isinstance(exc, Banned):
                    raise
                used_gql = True
                self._prefer_graphql = True
        if used_gql:
            items = await self._gql_reels_items(rid, is_highlight=True)
        for idx, raw in enumerate(items):
            yield map_highlight_item(_ensure_pk(raw), highlight_pk=highlight_id)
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
        items: list[dict[str, Any]] = []
        used_gql = self._prefer_graphql
        if not used_gql:
            try:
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
                items = [r for r in (reel.get("items") or []) if isinstance(r, dict)]
            except (RateLimited, Transient, AuthInvalid, BackendError, SchemaDrift) as exc:
                if isinstance(exc, Banned):
                    raise
                used_gql = True
                self._prefer_graphql = True
        if used_gql:
            items = await self._gql_reels_items(str(pk), is_highlight=False)
        for idx, raw in enumerate(items):
            yield map_story(_ensure_pk(raw))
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
        entries: list[Any] = []
        used_gql = self._prefer_graphql
        if not used_gql:
            try:
                payload = await self._get_json(
                    "/api/v1/web/search/topsearch/",
                    params={"query": query},
                )
                entries = list(payload.get("users") or [])
            except (RateLimited, Transient, AuthInvalid, BackendError, SchemaDrift) as exc:
                if isinstance(exc, Banned):
                    raise
                used_gql = True
                self._prefer_graphql = True
        if used_gql:
            data = await self._post_graphql(
                "PolarisAPITopsearchQuery",
                {"data": {"query": query, "context": "blended"}},
            )
            conn = data.get("xdt_api__v1__fbsearch__topsearch_connection") or {}
            entries = list(conn.get("users") or [])
        yielded = 0
        for entry in entries:
            u = entry.get("user") if isinstance(entry, dict) else None
            if not isinstance(u, dict):
                continue
            yield map_user(_ensure_pk(u))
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

    async def _gql_post_by_shortcode(self, code: str) -> Post:
        data = await self._post_graphql(
            "PolarisPostRootQuery",
            {
                "shortcode": code,
                "include_longform_landscape_cover": False,
                **_POST_ROOT_PV_FLAGS,
            },
            not_found_exc=lambda: PostNotFound(code),
        )
        items = (data.get("xdt_api__v1__media__shortcode__web_info") or {}).get("items") or []
        if not items or not isinstance(items[0], dict):
            raise PostNotFound(code)
        return map_post(_ensure_pk(items[0]))

    async def get_post_by_ref(self, ref: str) -> Post:
        cleaned = ref.strip()
        if cleaned.isdigit():
            return await self.get_post_v2(cleaned)
        story_ref = _extract_story_ref(cleaned)
        if story_ref is not None:
            username, story_pk = story_ref
            self._require_session("story_url")
            user_pk = await self.resolve_target(username)
            chosen: Story | None = None
            async for st in self.iter_user_stories(user_pk):
                if story_pk is None or st.pk == story_pk:
                    chosen = st
                    break
            if chosen is not None:
                return Post(
                    pk=chosen.pk,
                    code=chosen.pk,
                    taken_at=chosen.taken_at,
                    media_type=chosen.media_type,
                    media_urls=[chosen.media_url] if chosen.media_url else [],
                    thumbnail_url=chosen.thumbnail_url,
                    owner_pk=user_pk,
                    owner_username=username,
                )
            if story_pk:
                return await self.get_post_v2(story_pk)
            raise PostNotFound(ref)
        code = _extract_shortcode_from_ref(cleaned)
        if not code:
            raise PostNotFound(ref)
        if self.has_session:
            pk = shortcode_to_pk(code)
            try:
                return await self.get_post_v2(pk)
            except (RateLimited, Transient, AuthInvalid, BackendError, SchemaDrift) as exc:
                if isinstance(exc, Banned):
                    raise
                return await self._gql_post_by_shortcode(code)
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
