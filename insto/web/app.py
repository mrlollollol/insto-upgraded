"""FastAPI application for the insto Persian web dashboard and streaming proxy."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import io
import logging
import os
import shutil
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, status
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from insto import __version__
from insto._redact import redact_secrets
from insto.backends._cdn import (
    CT_TO_EXT,
    DEFAULT_BYTE_BUDGET,
    DEFAULT_TIMEOUT,
    MAX_REDIRECTS,
    _normalize_ct,
    _sniff,
    _validate_redirect,
    _validate_url,
)
from insto.cli import _build_backend
from insto.commands._base import _validate_username
from insto.commands.media import _post_to_flat_row
from insto.config import (
    BACKEND_AIOGRAPI,
    BACKEND_HIKERAPI,
    BACKEND_HYBRID,
    BACKEND_WEBSESSION,
    Config,
    config_file_path,
    load_config,
    normalize_backend,
    write_config,
)
from insto.exceptions import (
    AuthInvalid,
    BackendError,
    Banned,
    PostNotFound,
    PostPrivate,
    ProfileBlocked,
    ProfileDeleted,
    ProfileNotFound,
    ProfilePrivate,
    QuotaExhausted,
    RateLimited,
    Transient,
)
from insto.i18n import format_timestamp
from insto.models import Post, Profile
from insto.service.exporter import to_excel
from insto.service.facade import OsintFacade
from insto.service.history import HistoryStore
from insto.web.security import (
    SESSION_COOKIE_NAME,
    LoginRateLimiter,
    SessionPayload,
    client_ip,
    ensure_web_secret,
    issue_session_token,
    resolve_web_password,
    sanitize_filename,
    sign_media_token,
    verify_media_token,
    verify_password,
    verify_session_token,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"
_logger = logging.getLogger("insto.web")


class LoginBody(BaseModel):
    password: str = Field(min_length=1, max_length=256)


class WatchCreateBody(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    interval_seconds: int = Field(default=300, ge=300, le=86400)


class SettingsBody(BaseModel):
    backend: str = Field(default=BACKEND_HIKERAPI)
    hiker_token: str | None = None
    hiker_proxy: str | None = None
    aiograpi_username: str | None = None
    aiograpi_password: str | None = None
    aiograpi_totp_seed: str | None = None
    websession_cookie: str | None = None
    hq_media_upgrade: bool = True


class _WebRuntime:
    """Mutable runtime container holding config, facade, and security state."""

    def __init__(
        self,
        *,
        config: Config,
        facade: OsintFacade | None,
        secret: bytes,
        password: str,
        cdn_client: httpx.AsyncClient,
        manage_facade: bool = True,
    ) -> None:
        self.config = config
        self.facade = facade
        self.history: HistoryStore | None = facade.history if facade is not None else None
        self.secret = secret
        self.password = password
        self.cdn_client = cdn_client
        self.manage_facade = manage_facade
        self.rate_limiter = LoginRateLimiter()
        self.backend_error: str | None = None
        self.reload_lock = asyncio.Lock()

    async def ensure_initialized(self) -> None:
        if self.facade is not None:
            return
        await self.reload_from_config(self.config)

    async def reload_from_config(self, cfg: Config) -> None:
        async with self.reload_lock:
            self.config = cfg
            old_facade = self.facade
            old_history = self.history
            if self.history is None:
                self.history = HistoryStore(cfg.db_path)
            if (
                os.environ.get("INSTO_BACKEND") != "fake"
                and cfg.backend == BACKEND_HIKERAPI
                and not cfg.hiker_token
            ):
                self.facade = None
                self.backend_error = "توکن HikerAPI تنظیم نشده است. از بخش تنظیمات وارد کنید."
            elif (
                os.environ.get("INSTO_BACKEND") != "fake"
                and cfg.backend == BACKEND_AIOGRAPI
                and not (cfg.aiograpi_username and cfg.aiograpi_password)
            ):
                self.facade = None
                self.backend_error = "اطلاعات حساب aiograpi تنظیم نشده است."
            elif (
                os.environ.get("INSTO_BACKEND") != "fake"
                and cfg.backend == BACKEND_HYBRID
                and not cfg.hiker_token
            ):
                self.facade = None
                self.backend_error = "در حالت ترکیبی (Hybrid) توکن HikerAPI برای فالبک الزامی است."
            else:
                try:
                    backend = _build_backend(cfg)
                    self.facade = OsintFacade(
                        backend=backend,
                        history=self.history,
                        config=cfg,
                        cdn_client=self.cdn_client,
                        watch_role="repl",
                    )
                    self.backend_error = None
                except Exception as exc:
                    self.facade = None
                    self.backend_error = redact_secrets(str(exc))
                    if old_history is not None and old_history is not self.history:
                        old_history.close()
            if old_facade is not None and self.manage_facade and old_facade is not self.facade:
                with contextlib.suppress(Exception):
                    await old_facade.backend.aclose()

    async def aclose(self) -> None:
        if self.facade is not None and self.manage_facade:
            with contextlib.suppress(Exception):
                await self.facade.backend.aclose()
        if self.history is not None and self.manage_facade:
            with contextlib.suppress(Exception):
                self.history.close()
        if self.manage_facade:
            with contextlib.suppress(Exception):
                await self.cdn_client.aclose()


def _translate_backend_error(exc: BaseException) -> HTTPException:
    detail = redact_secrets(str(exc))
    if isinstance(exc, (ProfileNotFound, PostNotFound)):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=detail)
    if isinstance(exc, (ProfilePrivate, ProfileBlocked, ProfileDeleted, PostPrivate)):
        return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)
    if isinstance(exc, AuthInvalid):
        return HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=detail)
    if isinstance(exc, QuotaExhausted):
        return HTTPException(status_code=status.HTTP_402_PAYMENT_REQUIRED, detail=detail)
    if isinstance(exc, (RateLimited, Banned)):
        return HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=detail)
    if isinstance(exc, Transient):
        return HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=detail)
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=detail)


def _sign_dl(url: str | None, *, filename: str, secret: bytes) -> str | None:
    if not url:
        return None
    try:
        token = sign_media_token(url, filename=filename, secret=secret)
    except BackendError:
        return None
    return f"dl/{token}"


def _serialize_profile(profile: Profile, about: dict[str, Any], *, secret: bytes) -> dict[str, Any]:
    data = dataclasses.asdict(profile)
    data["avatar_dl"] = _sign_dl(
        profile.avatar_url,
        filename=f"{profile.username}_avatar_{profile.pk}",
        secret=secret,
    )
    data["about"] = {
        k: v for k, v in about.items() if k in {"country", "date", "former_usernames"} and v
    }
    return data


def _serialize_post(post: Post, *, secret: bytes) -> dict[str, Any]:
    media_items: list[dict[str, Any]] = []
    for idx, url in enumerate(post.media_urls):
        stem = f"{post.code}_{post.pk}" if idx == 0 else f"{post.code}_{post.pk}_{idx}"
        dl = _sign_dl(url, filename=stem, secret=secret)
        if dl is not None:
            media_items.append({"index": idx, "dl_url": dl})
    thumb_dl = _sign_dl(
        post.thumbnail_url or (post.media_urls[0] if post.media_urls else None),
        filename=f"{post.code}_thumb",
        secret=secret,
    )
    return {
        "pk": post.pk,
        "code": post.code,
        "media_type": post.media_type,
        "taken_at": post.taken_at,
        "taken_at_jalali": format_timestamp(post.taken_at, calendar="jalali", fa_digits=True),
        "caption": post.caption,
        "like_count": post.like_count,
        "comment_count": post.comment_count,
        "location_name": post.location_name,
        "hashtags": post.hashtags,
        "mentions": post.mentions,
        "owner_username": post.owner_username,
        "thumb_dl": thumb_dl,
        "media_items": media_items,
    }


def _is_https_request(request: Request) -> bool:
    proto = request.headers.get("x-forwarded-proto", "").lower()
    return request.url.scheme == "https" or proto == "https"


def _cookie_path(request: Request) -> str:
    prefix = request.headers.get("x-forwarded-prefix", "").rstrip("/")
    if prefix.startswith("/"):
        return prefix
    root_path = str(request.scope.get("root_path") or "").rstrip("/")
    return root_path or "/"


def _validate_clean_username(raw: str) -> str:
    cleaned = raw.lstrip("@").strip()
    if not cleaned:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="نام کاربری نمی‌تواند خالی باشد."
        )
    try:
        return _validate_username(cleaned)
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


async def _upgrade_posts_if_requested(
    facade: OsintFacade, posts: list[Post], *, hq: bool
) -> list[Post]:
    if not hq or not posts or not callable(getattr(facade.backend, "get_post_v2", None)):
        return posts
    sem = asyncio.Semaphore(3)

    async def _one(p: Post) -> Post:
        async with sem:
            return await facade._maybe_upgrade_post(p, upgrade_hq=True)

    return list(await asyncio.gather(*(_one(p) for p in posts)))


def _require_session(request: Request) -> SessionPayload:
    runtime: _WebRuntime = request.app.state.runtime
    token = request.cookies.get(SESSION_COOKIE_NAME)
    payload = verify_session_token(token, runtime.secret)
    if payload is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="احراز هویت الزامی است.",
        )
    return payload


def _require_csrf(
    request: Request,
    session: Annotated[SessionPayload, Depends(_require_session)],
) -> SessionPayload:
    header_csrf = request.headers.get("x-csrf-token", "")
    if not header_csrf or header_csrf != session.csrf:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="توکن امنیتی CSRF نامعتبر است.",
        )
    return session


def _require_facade(request: Request) -> OsintFacade:
    runtime: _WebRuntime = request.app.state.runtime
    if runtime.facade is None:
        msg = (
            runtime.backend_error
            or "اتصال اینستاگرام تنظیم نشده است. از بخش تنظیمات توکن وارد کنید."
        )
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=msg)
    return runtime.facade


SessionDep = Annotated[SessionPayload, Depends(_require_session)]
CsrfDep = Annotated[SessionPayload, Depends(_require_csrf)]
FacadeDep = Annotated[OsintFacade, Depends(_require_facade)]


def create_app(
    *,
    config: Config | None = None,
    facade: OsintFacade | None = None,
    web_password: str | None = None,
    web_secret: bytes | None = None,
    root_path: str | None = None,
) -> FastAPI:
    """Create the FastAPI app for insto web UI and signed CDN media streaming."""
    cfg = config if config is not None else load_config()
    secret = web_secret if web_secret is not None else ensure_web_secret()
    password = web_password if web_password is not None else resolve_web_password()
    cdn_client = (
        facade._cdn_client
        if facade is not None and facade._cdn_client is not None
        else httpx.AsyncClient(follow_redirects=False, timeout=DEFAULT_TIMEOUT)
    )
    runtime = _WebRuntime(
        config=cfg,
        facade=facade,
        secret=secret,
        password=password,
        cdn_client=cdn_client,
        manage_facade=(facade is None),
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await runtime.ensure_initialized()
        yield
        await runtime.aclose()

    _ = root_path  # retained for backwards-compatible signature; Nginx strips prefix
    app = FastAPI(
        title="insto Persian Web",
        version=__version__,
        lifespan=lifespan,
    )
    app.state.runtime = runtime

    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", include_in_schema=False)
    async def index() -> Response:
        index_file = STATIC_DIR / "index.html"
        if not index_file.is_file():
            return JSONResponse({"service": "insto-web", "version": __version__})
        return FileResponse(index_file, media_type="text/html; charset=utf-8")

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        usage = shutil.disk_usage(runtime.config.db_path.parent)
        return {
            "ok": True,
            "version": __version__,
            "backend_ready": runtime.facade is not None,
            "disk_free_mb": round(usage.free / (1024 * 1024), 1),
        }

    @app.post("/api/login")
    async def login(body: LoginBody, request: Request, response: Response) -> dict[str, Any]:
        ip = client_ip(request)
        runtime.rate_limiter.check(ip)
        if not verify_password(body.password, runtime.password):
            runtime.rate_limiter.record_failure(ip)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="رمز عبور اشتباه است.",
            )
        runtime.rate_limiter.reset(ip)
        token, payload = issue_session_token(runtime.secret)
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=token,
            httponly=True,
            secure=_is_https_request(request),
            samesite="lax",
            path=_cookie_path(request),
            max_age=12 * 3600,
        )
        return {"ok": True, "csrf": payload.csrf}

    @app.post("/api/logout")
    async def logout(
        request: Request,
        response: Response,
        _: CsrfDep,
    ) -> dict[str, bool]:
        response.delete_cookie(key=SESSION_COOKIE_NAME, path=_cookie_path(request))
        return {"ok": True}

    @app.get("/api/me")
    async def me(session: SessionDep) -> dict[str, Any]:
        return {"authenticated": True, "csrf": session.csrf}

    @app.get("/api/status")
    async def api_status(_: SessionDep) -> dict[str, Any]:
        usage = shutil.disk_usage(runtime.config.db_path.parent)
        quota_rem: int | None = None
        if runtime.facade is not None:
            quota_rem = runtime.facade.quota().remaining
        watches_count = len(runtime.history.list_watches()) if runtime.history is not None else 0
        return {
            "version": __version__,
            "backend": runtime.config.backend,
            "backend_ready": runtime.facade is not None,
            "backend_error": runtime.backend_error,
            "quota_remaining": quota_rem,
            "disk_free_mb": round(usage.free / (1024 * 1024), 1),
            "disk_total_mb": round(usage.total / (1024 * 1024), 1),
            "watches_count": watches_count,
            "has_hiker_token": bool(runtime.config.hiker_token),
            "has_aiograpi_user": bool(runtime.config.aiograpi_username),
            "has_websession_cookie": bool(runtime.config.websession_cookie),
            "hq_media_upgrade": runtime.config.hq_media_upgrade,
        }

    @app.get("/api/profile")
    async def api_profile(
        _: SessionDep,
        facade: FacadeDep,
        username: str = Query(..., min_length=1),
    ) -> dict[str, Any]:
        clean = _validate_clean_username(username)
        try:
            profile, about = await facade.profile_info(clean)
        except BackendError as exc:
            raise _translate_backend_error(exc) from exc
        return _serialize_profile(profile, about, secret=runtime.secret)

    @app.get("/api/posts")
    async def api_posts(
        _: SessionDep,
        facade: FacadeDep,
        username: str = Query(..., min_length=1),
        limit: int = Query(default=12, ge=1, le=50),
        hq: bool = Query(default=True),
    ) -> dict[str, Any]:
        clean = _validate_clean_username(username)
        try:
            posts = await facade.user_posts(clean, limit=limit)
            posts = await _upgrade_posts_if_requested(facade, posts, hq=hq)
        except BackendError as exc:
            raise _translate_backend_error(exc) from exc
        return {
            "username": clean,
            "items": [_serialize_post(p, secret=runtime.secret) for p in posts],
        }

    @app.get("/api/post")
    async def api_single_post(
        _: SessionDep,
        facade: FacadeDep,
        ref: str = Query(..., min_length=1),
        hq: bool = Query(default=True),
    ) -> dict[str, Any]:
        try:
            post = await facade.backend.get_post_by_ref(ref.strip())
            upgraded = await _upgrade_posts_if_requested(facade, [post], hq=hq)
            post = upgraded[0]
        except BackendError as exc:
            raise _translate_backend_error(exc) from exc
        return _serialize_post(post, secret=runtime.secret)

    @app.get("/api/stories")
    async def api_stories(
        _: SessionDep,
        facade: FacadeDep,
        username: str = Query(..., min_length=1),
    ) -> dict[str, Any]:
        clean = _validate_clean_username(username)
        try:
            stories = await facade.user_stories(clean)
        except BackendError as exc:
            raise _translate_backend_error(exc) from exc
        items: list[dict[str, Any]] = []
        for s in stories:
            items.append(
                {
                    "pk": s.pk,
                    "media_type": s.media_type,
                    "taken_at": s.taken_at,
                    "taken_at_jalali": format_timestamp(
                        s.taken_at, calendar="jalali", fa_digits=True
                    ),
                    "dl_url": _sign_dl(
                        s.media_url,
                        filename=f"{clean}_story_{s.pk}",
                        secret=runtime.secret,
                    ),
                    "thumb_dl": _sign_dl(
                        s.thumbnail_url or s.media_url,
                        filename=f"{clean}_story_thumb_{s.pk}",
                        secret=runtime.secret,
                    ),
                }
            )
        return {"username": clean, "items": items}

    @app.get("/api/highlights")
    async def api_highlights(
        _: SessionDep,
        facade: FacadeDep,
        username: str = Query(..., min_length=1),
    ) -> dict[str, Any]:
        clean = _validate_clean_username(username)
        try:
            highlights = await facade.user_highlights(clean)
        except BackendError as exc:
            raise _translate_backend_error(exc) from exc
        return {
            "username": clean,
            "items": [
                {
                    "pk": h.pk,
                    "title": h.title,
                    "item_count": h.item_count,
                    "cover_dl": _sign_dl(
                        h.cover_url,
                        filename=f"{clean}_hl_cover_{h.pk}",
                        secret=runtime.secret,
                    ),
                }
                for h in highlights
            ],
        }

    @app.get("/api/highlights/{highlight_pk}")
    async def api_highlight_items(
        highlight_pk: str,
        _: SessionDep,
        facade: FacadeDep,
    ) -> dict[str, Any]:
        try:
            items = await facade.highlight_items(highlight_pk)
        except BackendError as exc:
            raise _translate_backend_error(exc) from exc
        return {
            "highlight_pk": highlight_pk,
            "items": [
                {
                    "pk": it.pk,
                    "media_type": it.media_type,
                    "taken_at": it.taken_at,
                    "taken_at_jalali": format_timestamp(
                        it.taken_at, calendar="jalali", fa_digits=True
                    ),
                    "dl_url": _sign_dl(
                        it.media_url,
                        filename=f"highlight_{it.pk}",
                        secret=runtime.secret,
                    ),
                    "thumb_dl": _sign_dl(
                        it.thumbnail_url or it.media_url,
                        filename=f"highlight_thumb_{it.pk}",
                        secret=runtime.secret,
                    ),
                }
                for it in items
            ],
        }

    @app.get("/api/export/{kind}")
    async def api_export_xlsx(
        kind: str,
        _: SessionDep,
        facade: FacadeDep,
        username: str = Query(..., min_length=1),
        limit: int = Query(default=25, ge=1, le=200),
    ) -> Response:
        clean = _validate_clean_username(username)
        allowed = {"posts", "followers", "followings", "hashtags", "mentions", "fans"}
        if kind not in allowed:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="نوع خروجی پشتیبانی نمی‌شود.",
            )
        try:
            rows: list[dict[str, Any]]
            if kind == "posts":
                posts = await facade.user_posts(clean, limit=limit)
                rows = [_post_to_flat_row(p) for p in posts]
            elif kind == "followers":
                users = await facade.followers(clean, limit=limit)
                rows = [dataclasses.asdict(u) for u in users]
            elif kind == "followings":
                users = await facade.followings(clean, limit=limit)
                rows = [dataclasses.asdict(u) for u in users]
            elif kind == "hashtags":
                top = await facade.hashtags(clean, limit=limit)
                rows = [{"hashtag": k, "count": v} for k, v in top.items]
            elif kind == "mentions":
                top = await facade.mentions(clean, limit=limit)
                rows = [{"mention": k, "count": v} for k, v in top.items]
            else:
                fans = await facade.fans(clean, limit=min(limit, 30))
                rows = [
                    {
                        "username": f.username,
                        "score": f.score,
                        "likes": f.likes,
                        "comments": f.comments,
                    }
                    for f in fans.items
                ]
        except BackendError as exc:
            raise _translate_backend_error(exc) from exc

        buf = io.BytesIO()
        to_excel(rows, command=kind, target=clean, dest=buf, lang="fa", calendar="jalali")
        safe_name = sanitize_filename(f"{clean}_{kind}") + ".xlsx"
        return Response(
            content=buf.getvalue(),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{safe_name}"'},
        )

    @app.get("/api/watches")
    async def api_list_watches(_: SessionDep) -> dict[str, Any]:
        if runtime.history is None:
            return {"items": []}
        specs = await runtime.history.list_watches_async()
        return {
            "items": [
                {
                    "user": s.user,
                    "interval_seconds": s.interval_seconds,
                    "status": s.status,
                    "last_ok": s.last_ok,
                    "last_ok_jalali": format_timestamp(
                        s.last_ok, calendar="jalali", fa_digits=True
                    ),
                    "last_error": redact_secrets(s.last_error) if s.last_error else None,
                    "consecutive_errors": s.consecutive_errors,
                }
                for s in specs
            ]
        }

    @app.post("/api/watches")
    async def api_add_watch(
        body: WatchCreateBody,
        _: CsrfDep,
    ) -> dict[str, Any]:
        if runtime.history is None:
            raise HTTPException(status_code=503, detail="دیتابیس تاریخچه در دسترس نیست.")
        clean = _validate_clean_username(body.username).lower()
        reg = await runtime.history.register_watch_async(
            clean,
            body.interval_seconds,
            max_watches=runtime.config.max_watches,
        )
        if reg.kind == "full":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="ظرفیت پایش‌های هم‌زمان تکمیل است.",
            )
        return {"ok": True, "kind": reg.kind, "user": clean}

    @app.delete("/api/watches/{username}")
    async def api_delete_watch(
        username: str,
        _: CsrfDep,
    ) -> dict[str, Any]:
        if runtime.history is None:
            raise HTTPException(status_code=503, detail="دیتابیس تاریخچه در دسترس نیست.")
        clean = _validate_clean_username(username).lower()
        removed = await runtime.history.delete_watch_async(clean)
        if not removed:
            raise HTTPException(status_code=404, detail="این نام کاربری در فهرست پایش نیست.")
        return {"ok": True, "user": clean}

    @app.post("/api/settings")
    async def api_update_settings(
        body: SettingsBody,
        _: CsrfDep,
    ) -> dict[str, Any]:
        backend = normalize_backend(body.backend)
        if backend not in {
            BACKEND_HIKERAPI,
            BACKEND_AIOGRAPI,
            BACKEND_WEBSESSION,
            BACKEND_HYBRID,
        }:
            raise HTTPException(status_code=400, detail="بک‌اند نامعتبر است.")

        existing = runtime.config
        token = (
            body.hiker_token.strip()
            if body.hiker_token and body.hiker_token.strip()
            else existing.hiker_token
        )
        proxy = (
            body.hiker_proxy.strip()
            if body.hiker_proxy is not None and body.hiker_proxy.strip()
            else existing.hiker_proxy
        )
        aio_user = (
            body.aiograpi_username.strip()
            if body.aiograpi_username and body.aiograpi_username.strip()
            else existing.aiograpi_username
        )
        aio_pass = (
            body.aiograpi_password
            if body.aiograpi_password
            else existing.aiograpi_password
        )
        aio_totp = (
            body.aiograpi_totp_seed.strip()
            if body.aiograpi_totp_seed and body.aiograpi_totp_seed.strip()
            else existing.aiograpi_totp_seed
        )
        ws_cookie = (
            body.websession_cookie.strip()
            if body.websession_cookie and body.websession_cookie.strip()
            else existing.websession_cookie
        )
        payload: dict[str, Any] = {
            "backend": backend,
            "output_dir": str(existing.output_dir),
            "db_path": str(existing.db_path),
            "lang": "fa",
            "calendar": "jalali",
            "downloads": {
                "hq_upgrade": body.hq_media_upgrade,
                "skip_existing": existing.skip_existing,
                "save_metadata": existing.save_metadata,
                "concurrency": existing.download_concurrency,
            },
            "watch": {
                "max_watches": existing.max_watches,
            },
            "web": {
                "public_url": existing.web_public_url,
            },
        }
        if token or proxy:
            hiker_sec: dict[str, Any] = {}
            if token:
                hiker_sec["token"] = token
            if proxy:
                hiker_sec["proxy"] = proxy
            payload["hikerapi"] = hiker_sec
        if aio_user or aio_pass or aio_totp:
            aio_sec: dict[str, Any] = {}
            if aio_user:
                aio_sec["username"] = aio_user
            if aio_pass:
                aio_sec["password"] = aio_pass
            if aio_totp:
                aio_sec["totp_seed"] = aio_totp
            payload["aiograpi"] = aio_sec
        if ws_cookie:
            payload["websession"] = {"cookie": ws_cookie}

        write_config(payload)
        new_cfg = load_config()
        await runtime.reload_from_config(new_cfg)
        return {
            "ok": True,
            "backend_ready": runtime.facade is not None,
            "backend_error": runtime.backend_error,
            "config_path": str(config_file_path()),
        }

    @app.get("/dl/{token}")
    async def stream_media(
        token: str,
        download: int = Query(default=0),
    ) -> StreamingResponse:
        url, filename = verify_media_token(token, secret=runtime.secret, now=int(time.time()))
        _validate_url(url)

        current_url = url
        client = runtime.cdn_client
        resp: httpx.Response | None = None
        for _ in range(MAX_REDIRECTS + 1):
            req = client.build_request("GET", current_url)
            resp = await client.send(req, stream=True, follow_redirects=False)
            if 300 <= resp.status_code < 400:
                location = resp.headers.get("location")
                await resp.aclose()
                resp = None
                if not location:
                    raise HTTPException(status_code=502, detail="ریدایرکت نامعتبر از CDN")
                current_url = _validate_redirect(current_url, location)
                continue
            break

        if resp is None:
            raise HTTPException(status_code=502, detail="تعداد ریدایرکت CDN بیش از حد مجاز بود")
        if resp.status_code != 200:
            code = resp.status_code
            await resp.aclose()
            raise HTTPException(status_code=502, detail=f"خطای دریافت از CDN: HTTP {code}")

        declared_ct = _normalize_ct(resp.headers.get("content-type"))
        ext = CT_TO_EXT.get(declared_ct or "", "")
        chunks_iter = resp.aiter_bytes(64 * 1024)
        first_chunk = b""
        try:
            async for chunk in chunks_iter:
                if chunk:
                    first_chunk = chunk
                    break
        except Exception as exc:
            await resp.aclose()
            raise HTTPException(status_code=502, detail="خطا در خواندن جریان رسانه") from exc

        if not ext and first_chunk:
            sniffed = _sniff(first_chunk[:512])
            if sniffed is not None:
                ext, declared_ct = sniffed
        if not ext:
            ext = ".jpg" if (declared_ct or "").startswith("image/") else ".mp4"
        media_type = declared_ct or "application/octet-stream"
        disp = "attachment" if download else "inline"
        full_name = f"{filename}{ext}"

        async def _body() -> AsyncIterator[bytes]:
            total = 0
            try:
                if first_chunk:
                    total += len(first_chunk)
                    yield first_chunk
                async for chunk in chunks_iter:
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > DEFAULT_BYTE_BUDGET:
                        break
                    yield chunk
            finally:
                await resp.aclose()

        return StreamingResponse(
            _body(),
            media_type=media_type,
            headers={
                "Content-Disposition": f'{disp}; filename="{full_name}"',
                "Cache-Control": "private, max-age=300",
            },
        )

    return app
