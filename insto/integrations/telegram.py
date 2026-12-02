"""Telegram bot and real-time Watch notifier for insto."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import io
import json
import logging
import os
import re
import shutil
import signal
import struct
from pathlib import Path
from typing import Any

import httpx

from insto._redact import redact_secrets
from insto.backends._cdn import (
    CT_TO_EXT,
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
    Config,
    config_dir,
    config_file_path,
    ensure_config_dir,
    load_config,
)
from insto.exceptions import BackendError
from insto.i18n import format_timestamp, to_persian_digits
from insto.models import Post, Profile
from insto.service.exporter import to_excel
from insto.service.facade import OsintFacade, WatchCheckResult
from insto.service.history import HistoryStore
from insto.service.watch import WatchManager
from insto.service.watch_daemon import WatchDaemon
from insto.service.watch_lock import WatchProcessLock
from insto.web.security import (
    LoginRateLimiter,
    ensure_web_secret,
    resolve_web_password,
    sign_media_token,
    verify_password,
)

TELEGRAM_API_BASE = "https://api.telegram.org"
TELEGRAM_MAX_BYTES = 45 * 1024 * 1024
_IG_POST_URL_RE = re.compile(
    r"https?://(?:www\.)?instagram\.com/(?:p|reel|reels|tv)/[A-Za-z0-9_-]+/?",
    re.IGNORECASE,
)
_IG_STORY_URL_RE = re.compile(
    r"https?://(?:www\.)?instagram\.com/stories/([A-Za-z0-9._]+)(?:/(\d+))?/?",
    re.IGNORECASE,
)
_USERNAME_RE = re.compile(r"^@?([A-Za-z0-9._]{1,30})$")
_logger = logging.getLogger("insto.telegram")


def _image_dimensions(data: bytes) -> tuple[int, int] | None:
    """Return ``(width, height)`` for JPEG or PNG bytes when determinable."""
    if len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n":
        w, h = struct.unpack(">II", data[16:24])
        return (w, h) if w > 0 and h > 0 else None
    if len(data) >= 4 and data[:3] == b"\xff\xd8\xff":
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                i += 1
                continue
            marker = data[i + 1]
            if marker in (0xC0, 0xC1, 0xC2):
                h, w = struct.unpack(">HH", data[i + 5 : i + 9])
                return (w, h) if w > 0 and h > 0 else None
            if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
                i += 2
                continue
            seg_len = struct.unpack(">H", data[i + 2 : i + 4])[0]
            if seg_len < 2:
                break
            i += 2 + seg_len
    return None


def _format_size(num_bytes: int) -> str:
    if num_bytes >= 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.2f} MB"
    return f"{num_bytes / 1024:.1f} KB"


class _ChatAuthStore:
    """Persist authorized Telegram chat IDs with 0600 permissions."""

    def __init__(self, path: Path, static_ids: list[int] | None = None) -> None:
        self._path = path
        self._static = {int(x) for x in (static_ids or [])}
        self._dynamic = self._load()

    def _load(self) -> set[int]:
        if not self._path.is_file():
            return set()
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except Exception:
            return set()
        if not isinstance(raw, list):
            return set()
        out: set[int] = set()
        for item in raw:
            with contextlib.suppress(TypeError, ValueError):
                out.add(int(item))
        return out

    def _save(self) -> None:
        ensure_config_dir()
        tmp = self._path.with_name(self._path.name + ".part")
        data = json.dumps(sorted(self._dynamic)).encode("utf-8")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
        except Exception:
            if tmp.exists():
                tmp.unlink()
            raise
        os.replace(tmp, self._path)
        os.chmod(self._path, 0o600)

    def is_authorized(self, chat_id: int) -> bool:
        return chat_id in self._static or chat_id in self._dynamic

    def authorize(self, chat_id: int) -> None:
        if chat_id not in self._dynamic:
            self._dynamic.add(chat_id)
            self._save()

    def all_chats(self) -> list[int]:
        return sorted(self._static | self._dynamic)


def _format_profile_text(p: Profile) -> str:
    access = "خصوصی" if p.is_private else "عمومی"
    ver = "بله" if p.is_verified else "خیر"
    lines = [
        f"پروفایل @{p.username} ({access})",
        f"نام: {p.full_name or '—'}",
        f"تاییدشده (تیک آبی): {ver}",
        f"پست‌ها: {to_persian_digits(f'{p.media_count:,}')}",
        f"دنبال‌کننده: {to_persian_digits(f'{p.follower_count:,}')}",
        f"دنبال‌شونده: {to_persian_digits(f'{p.following_count:,}')}",
    ]
    if p.biography:
        lines.append(f"\nبیوگرافی:\n{p.biography[:600]}")
    if p.external_url:
        lines.append(f"\nلینک: {p.external_url}")
    return "\n".join(lines)


def _format_watch_alert(username: str, result: WatchCheckResult) -> str:
    lines: list[str] = [f"گزارش پایش برای @{username}"]
    changes = result.diff.get("changes") or {}
    field_map = {
        "username": "نام کاربری",
        "full_name": "نام کامل",
        "biography": "بیوگرافی",
        "external_url": "لینک",
        "is_private": "وضعیت خصوصی",
        "is_verified": "تیک آبی",
        "follower_count": "تعداد فالوئر",
        "following_count": "تعداد فالووینگ",
        "media_count": "تعداد پست",
        "avatar": "تصویر پروفایل",
    }
    for key, delta in sorted(changes.items()):
        lbl = field_map.get(key, key)
        if key == "avatar":
            lines.append(f"• {lbl} تغییر کرد")
        else:
            lines.append(f"• {lbl}: {delta.get('old')!r} ← {delta.get('new')!r}")
    if result.new_posts:
        lines.append(f"• {to_persian_digits(str(len(result.new_posts)))} پست جدید منتشر شد")
    if result.new_stories:
        lines.append(f"• {to_persian_digits(str(len(result.new_stories)))} استوری جدید ثبت شد")
    return "\n".join(lines)


class TelegramBotRunner:
    """Async Telegram long-polling bot + WatchDaemon coordinator."""

    def __init__(
        self,
        *,
        config: Config,
        facade: OsintFacade | None = None,
        tg_client: httpx.AsyncClient | None = None,
        cdn_client: httpx.AsyncClient | None = None,
        api_base: str = TELEGRAM_API_BASE,
        web_secret: bytes | None = None,
        web_password: str | None = None,
    ) -> None:
        if not config.telegram_bot_token:
            raise BackendError("توکن ربات تلگرام (INSTO_TELEGRAM_BOT_TOKEN) تنظیم نشده است.")
        self.config = config
        self.token = config.telegram_bot_token
        self.api_base = api_base.rstrip("/")
        self._owns_tg_client = tg_client is None
        self.tg_client = (
            tg_client
            if tg_client is not None
            else httpx.AsyncClient(timeout=httpx.Timeout(40.0, connect=10.0))
        )
        self._owns_cdn_client = cdn_client is None and (
            facade is None or facade._cdn_client is None
        )
        self.cdn_client = (
            cdn_client
            if cdn_client is not None
            else (
                facade._cdn_client
                if facade is not None and facade._cdn_client is not None
                else httpx.AsyncClient(follow_redirects=False, timeout=30.0)
            )
        )
        self._owns_facade = facade is None
        self.history: HistoryStore = (
            facade.history if facade is not None else HistoryStore(config.db_path)
        )
        self.facade: OsintFacade | None = facade
        self.backend_error: str | None = None
        self.web_secret = web_secret if web_secret is not None else ensure_web_secret()
        self.web_password = web_password if web_password is not None else resolve_web_password()
        self.auth = _ChatAuthStore(
            config_dir() / "telegram_chats.json",
            config.telegram_allowed_chat_ids,
        )
        self.rate_limiter = LoginRateLimiter()
        self.manager: WatchManager | None = None
        self.daemon: WatchDaemon | None = None
        self._config_mtime: float | None = self._read_config_mtime()
        self._offset: int = 0
        self._daemon_task: asyncio.Task[None] | None = None

    def _read_config_mtime(self) -> float | None:
        p = config_file_path()
        if p.is_file():
            with contextlib.suppress(OSError):
                return p.stat().st_mtime
        return None

    async def _ensure_facade(self) -> OsintFacade | None:
        cur_mtime = self._read_config_mtime()
        if self.facade is not None and cur_mtime == self._config_mtime:
            return self.facade
        if not self._owns_facade and self.facade is not None:
            return self.facade
        if cur_mtime != self._config_mtime or self.facade is None:
            self._config_mtime = cur_mtime
            new_cfg = load_config()
            if (
                os.environ.get("INSTO_BACKEND") != "fake"
                and new_cfg.backend == BACKEND_HIKERAPI
                and not new_cfg.hiker_token
            ):
                self.backend_error = "توکن HikerAPI تنظیم نشده است."
                return None
            if (
                os.environ.get("INSTO_BACKEND") != "fake"
                and new_cfg.backend == BACKEND_AIOGRAPI
                and not (new_cfg.aiograpi_username and new_cfg.aiograpi_password)
            ):
                self.backend_error = "اطلاعات حساب aiograpi تنظیم نشده است."
                return None
            if (
                os.environ.get("INSTO_BACKEND") != "fake"
                and new_cfg.backend == BACKEND_HYBRID
                and not new_cfg.hiker_token
            ):
                self.backend_error = "در حالت Hybrid توکن HikerAPI برای فالبک تنظیم نشده است."
                return None
            try:
                backend = _build_backend(new_cfg)
                old = self.facade
                self.config = new_cfg
                self.facade = OsintFacade(
                    backend=backend,
                    history=self.history,
                    config=new_cfg,
                    cdn_client=self.cdn_client,
                    watches=self.manager
                    or WatchManager(
                        WatchProcessLock(self.history.path),
                        release_when_empty=False,
                        max_watches=new_cfg.max_watches,
                    ),
                    watch_role="daemon",
                )
                self.backend_error = None
                if old is not None:
                    with contextlib.suppress(Exception):
                        await old.backend.aclose()
            except Exception as exc:
                self.backend_error = redact_secrets(str(exc))
                return None
        return self.facade

    async def _tg_call(
        self,
        method: str,
        *,
        json_body: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        files: dict[str, tuple[str, bytes, str]] | None = None,
    ) -> Any:
        url = f"{self.api_base}/bot{self.token}/{method}"
        if files is not None:
            resp = await self.tg_client.post(url, data=data or {}, files=files)
        else:
            resp = await self.tg_client.post(url, json=json_body or {})
        resp.raise_for_status()
        payload = resp.json()
        if not payload.get("ok"):
            raise BackendError(f"Telegram API error: {payload.get('description', 'unknown')}")
        return payload.get("result")

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        reply_markup: dict[str, Any] | None = None,
    ) -> None:
        body: dict[str, Any] = {"chat_id": chat_id, "text": text[:4000]}
        if reply_markup is not None:
            body["reply_markup"] = reply_markup
        await self._tg_call("sendMessage", json_body=body)

    async def _fetch_cdn_bytes(self, url: str) -> tuple[bytes, str, str] | None:
        """Download up to ``TELEGRAM_MAX_BYTES`` from IG CDN; return None if oversized."""
        _validate_url(url)
        current_url = url
        resp: httpx.Response | None = None
        for _ in range(MAX_REDIRECTS + 1):
            req = self.cdn_client.build_request("GET", current_url)
            resp = await self.cdn_client.send(req, stream=True, follow_redirects=False)
            if 300 <= resp.status_code < 400:
                location = resp.headers.get("location")
                await resp.aclose()
                resp = None
                if not location:
                    return None
                current_url = _validate_redirect(current_url, location)
                continue
            break

        if resp is None or resp.status_code != 200:
            if resp is not None:
                await resp.aclose()
            return None

        try:
            cl = resp.headers.get("content-length")
            if cl and cl.isdigit() and int(cl) > TELEGRAM_MAX_BYTES:
                return None
            declared_ct = _normalize_ct(resp.headers.get("content-type"))
            buf = bytearray()
            async for chunk in resp.aiter_bytes(64 * 1024):
                if not chunk:
                    continue
                if len(buf) + len(chunk) > TELEGRAM_MAX_BYTES:
                    return None
                buf.extend(chunk)
        finally:
            await resp.aclose()

        if not buf:
            return None
        ext = CT_TO_EXT.get(declared_ct or "", "")
        if not ext:
            sniffed = _sniff(bytes(buf[:512]))
            if sniffed is not None:
                ext, declared_ct = sniffed
        ext = ext or ".jpg"
        mime = declared_ct or ("video/mp4" if ext in {".mp4", ".mov"} else "image/jpeg")
        return bytes(buf), ext, mime

    async def send_cdn_media(
        self,
        chat_id: int,
        url: str,
        *,
        filename: str,
        caption: str = "",
    ) -> None:
        """Deliver IG CDN media directly to Telegram or fall back to signed web URL if >45 MB."""
        token = sign_media_token(url, filename=filename, secret=self.web_secret)
        link = f"{self.config.web_public_url.rstrip('/')}/dl/{token}?download=1"
        fetched = await self._fetch_cdn_bytes(url)
        if fetched is None:
            msg = (
                f"{caption}\n\n"
                f"فایل بزرگ‌تر از سقف ۴۵ مگابایت تلگرام است؛ دریافت کیفیت اصلی:\n{link}"
            )
            await self.send_message(chat_id, msg.strip())
            return

        data_bytes, ext, mime = fetched
        full_name = f"{filename}{ext}"
        dims = _image_dimensions(data_bytes)
        size_lbl = _format_size(len(data_bytes))
        quality_line = (
            f"کیفیت اصلی: {dims[0]}×{dims[1]} · {size_lbl}"
            if dims is not None
            else f"حجم فایل اصلی: {size_lbl}"
        )
        full_cap = f"{caption}\n{quality_line}".strip() if caption else quality_line
        cap = full_cap[:1000]

        form_data: dict[str, Any] = {"chat_id": str(chat_id), "caption": cap}
        if self.config.web_public_url.startswith("https://"):
            form_data["reply_markup"] = json.dumps(
                {
                    "inline_keyboard": [
                        [{"text": "دانلود مستقیم کیفیت اصلی (CDN)", "url": link}]
                    ]
                }
            )

        if ext in {".mp4", ".mov"}:
            await self._tg_call(
                "sendVideo",
                data=form_data,
                files={"video": (full_name, data_bytes, mime)},
            )
        else:
            # Disable Telegram content-type detection so JPEG bytes stay 100% untouched.
            form_data["disable_content_type_detection"] = "true"
            await self._tg_call(
                "sendDocument",
                data=form_data,
                files={"document": (full_name, data_bytes, mime)},
            )

    async def _send_post(self, chat_id: int, post: Post, *, prefix: str = "") -> None:
        ts_str = format_timestamp(post.taken_at, calendar="jalali", fa_digits=True)
        head = f"{prefix}پست @{post.owner_username or '_'} · {ts_str}".strip()
        cap_body = f"{head}\n\n{post.caption}".strip() if post.caption else head
        if not post.media_urls:
            await self.send_message(chat_id, cap_body)
            return
        for idx, url in enumerate(post.media_urls):
            slide_cap = cap_body if idx == 0 else f"اسلاید {to_persian_digits(str(idx + 1))}"
            await self.send_cdn_media(
                chat_id,
                url,
                filename=f"{post.code}_{post.pk}_{idx}",
                caption=slide_cap,
            )

    async def handle_watch_tick(self, user: str) -> None:
        facade = await self._ensure_facade()
        if facade is None:
            return
        result = await facade.watch_check_rich(
            user,
            post_limit=12,
            check_stories=True,
            upgrade_hq=True,
        )
        if result.diff.get("first_seen"):
            return
        has_changes = bool(result.diff.get("changes"))
        if not has_changes and not result.new_posts and not result.new_stories:
            return

        chats = self.auth.all_chats()
        if not chats:
            return
        summary = _format_watch_alert(user, result)
        for chat_id in chats:
            with contextlib.suppress(Exception):
                await self.send_message(chat_id, summary)
                if "avatar" in (result.diff.get("changes") or {}) and result.profile.avatar_url:
                    await self.send_cdn_media(
                        chat_id,
                        result.profile.avatar_url,
                        filename=f"{user}_avatar",
                        caption=f"آواتار جدید @{user} (کیفیت اصلی)",
                    )
                for post in result.new_posts[:3]:
                    await self._send_post(chat_id, post, prefix="پست جدید · ")
                for story in result.new_stories[:5]:
                    if story.media_url:
                        ts_str = format_timestamp(
                            story.taken_at, calendar="jalali", fa_digits=True
                        )
                        await self.send_cdn_media(
                            chat_id,
                            story.media_url,
                            filename=f"{user}_story_{story.pk}",
                            caption=f"استوری جدید @{user} · {ts_str}",
                        )

    async def start_daemon(self, stop_event: asyncio.Event) -> None:
        if self.manager is None:
            self.manager = WatchManager(
                WatchProcessLock(self.history.path),
                release_when_empty=False,
                max_watches=self.config.max_watches,
            )
        self.daemon = WatchDaemon(
            history=self.history,
            manager=self.manager,
            tick_factory=lambda u: lambda: self.handle_watch_tick(u),
            role="daemon",
        )
        await self.daemon.start()
        self._daemon_task = asyncio.create_task(
            self.daemon.run(stop_event), name="insto-telegram-watch-daemon"
        )

    async def process_update(self, update: dict[str, Any]) -> None:
        if "callback_query" in update:
            await self._handle_callback(update["callback_query"])
            return
        msg = update.get("message")
        if not isinstance(msg, dict):
            return
        chat = msg.get("chat") or {}
        chat_id = chat.get("id")
        text = str(msg.get("text") or "").strip()
        if not isinstance(chat_id, int) or not text:
            return

        if text.startswith("/auth"):
            await self._cmd_auth(chat_id, text)
            return

        if not self.auth.is_authorized(chat_id):
            await self.send_message(
                chat_id,
                "دسترسی غیرمجاز است. برای فعال‌سازی ربات دستور زیر را با رمز پنل وب بفرستید:\n"
                "/auth <password>",
            )
            return

        if text.startswith(("/start", "/help")):
            await self.send_message(chat_id, self._help_text())
            return

        if text.startswith("/status"):
            await self._cmd_status(chat_id)
            return

        if text.startswith("/watching"):
            await self._cmd_watching(chat_id)
            return

        if text.startswith("/unwatch"):
            await self._cmd_unwatch(chat_id, text)
            return

        if text.startswith("/watch"):
            await self._cmd_watch(chat_id, text)
            return

        facade = await self._ensure_facade()
        if facade is None:
            fallback_msg = (
                "اتصال اینستاگرام تنظیم نشده است. از پنل وب وارد شوید:\n"
                f"{self.config.web_public_url}"
            )
            await self.send_message(chat_id, self.backend_error or fallback_msg)
            return

        try:
            story_match = _IG_STORY_URL_RE.search(text)
            if story_match:
                uname = _validate_username(story_match.group(1))
                if uname != "highlights":
                    await self._send_story_by_link(chat_id, facade, uname, story_match.group(2))
                    return

            url_match = _IG_POST_URL_RE.search(text)
            if url_match:
                post = await facade.backend.get_post_by_ref(url_match.group(0))
                post = await facade._maybe_upgrade_post(post, upgrade_hq=True)
                await self._send_post(chat_id, post)
                return

            if text.startswith("/posts"):
                await self._cmd_posts(chat_id, facade, text)
                return
            if text.startswith("/stories"):
                await self._cmd_stories(chat_id, facade, text)
                return
            if text.startswith("/excel"):
                await self._cmd_excel(chat_id, facade, text)
                return
            if text.startswith("/profile"):
                parts = text.split(maxsplit=1)
                if len(parts) < 2:
                    await self.send_message(chat_id, "مثال: /profile natgeo")
                    return
                await self._cmd_profile(chat_id, facade, parts[1])
                return

            m = _USERNAME_RE.fullmatch(text)
            if m:
                await self._cmd_profile(chat_id, facade, m.group(1))
                return

            await self.send_message(chat_id, self._help_text())
        except BackendError as exc:
            await self.send_message(chat_id, f"خطا: {redact_secrets(str(exc))}")
        except Exception as exc:
            _logger.exception("telegram handler failed")
            await self.send_message(chat_id, f"خطای غیرمنتظره: {redact_secrets(str(exc))}")

    def _help_text(self) -> str:
        return (
            "ربات هوشمند اینستو (کیفیت اصلی + پایش لحظه‌ای)\n\n"
            "• ارسال مستقیم لینک پست یا ریلز اینستاگرام ← دانلود با کیفیت اصلی\n"
            "• ارسال نام کاربری (مثلاً @natgeo) ← پروفایل + دکمه‌های سریع\n"
            "• /posts <username> [تعداد] ← دانلود آخرین پست‌ها\n"
            "• /stories <username> ← دانلود استوری‌های فعال\n"
            "• /excel <username> ← فایل اکسل فارسی (RTL) پست‌ها\n"
            "• /watch <username> [دقیقه] ← پایش پست/استوری/پروفایل جدید\n"
            "• /unwatch <username> و /watching ← مدیریت پایش‌ها\n"
            "• /status ← وضعیت سهمیه و فضای دیسک سرور"
        )

    async def _cmd_auth(self, chat_id: int, text: str) -> None:
        key = f"tg:{chat_id}"
        try:
            self.rate_limiter.check(key)
        except Exception:
            await self.send_message(chat_id, "تعداد تلاش ناموفق زیاد بود. ۵ دقیقه صبر کنید.")
            return
        parts = text.split(maxsplit=1)
        if len(parts) < 2 or not verify_password(parts[1].strip(), self.web_password):
            self.rate_limiter.record_failure(key)
            await self.send_message(chat_id, "رمز عبور نادرست است.")
            return
        self.rate_limiter.reset(key)
        self.auth.authorize(chat_id)
        await self.send_message(
            chat_id,
            "احراز هویت تایید شد. ربات آماده استفاده است!\n\n" + self._help_text(),
        )

    async def _cmd_status(self, chat_id: int) -> None:
        facade = await self._ensure_facade()
        usage = shutil.disk_usage(self.config.db_path.parent)
        free_mb = round(usage.free / (1024 * 1024), 1)
        watches = await self.history.list_watches_async()
        quota_str = "نامشخص"
        if facade is not None and facade.quota().remaining is not None:
            quota_str = to_persian_digits(str(facade.quota().remaining))
        status_txt = (
            f"وضعیت سرویس: {'متصل' if facade is not None else 'نیاز به تنظیم توکن'}\n"
            f"بک‌اند: {self.config.backend}\n"
            f"سهمیه باقی‌مانده: {quota_str}\n"
            f"پایش‌های ثبت‌شده: {to_persian_digits(str(len(watches)))}\n"
            f"فضای آزاد دیسک: {to_persian_digits(str(free_mb))} MB"
        )
        await self.send_message(chat_id, status_txt)

    async def _cmd_profile(self, chat_id: int, facade: OsintFacade, raw_user: str) -> None:
        username = _validate_username(raw_user.lstrip("@").strip())
        profile = await facade.profile(username)
        summary = _format_profile_text(profile)
        keyboard = {
            "inline_keyboard": [
                [
                    {"text": "پست‌های اخیر (۳ مورد)", "callback_data": f"posts:{profile.username}"},
                    {"text": "استوری‌های فعال", "callback_data": f"stories:{profile.username}"},
                ],
                [
                    {"text": "اکسل پست‌ها", "callback_data": f"excel:{profile.username}"},
                    {"text": "شروع پایش", "callback_data": f"watch:{profile.username}"},
                ],
            ]
        }
        if profile.avatar_url:
            await self.send_cdn_media(
                chat_id,
                profile.avatar_url,
                filename=f"{profile.username}_avatar_{profile.pk}",
                caption=summary,
            )
            await self.send_message(
                chat_id,
                f"عملیات سریع برای @{profile.username}:",
                reply_markup=keyboard,
            )
        else:
            await self.send_message(chat_id, summary, reply_markup=keyboard)

    async def _cmd_posts(self, chat_id: int, facade: OsintFacade, text: str) -> None:
        parts = text.split()
        if len(parts) < 2:
            await self.send_message(chat_id, "مثال: /posts natgeo 3")
            return
        username = _validate_username(parts[1].lstrip("@").strip())
        count = 3
        if len(parts) >= 3 and parts[2].isdigit():
            count = max(1, min(10, int(parts[2])))
        posts = await facade.user_posts(username, limit=count)
        if not posts:
            await self.send_message(chat_id, f"پستی برای @{username} یافت نشد.")
            return
        for p in posts:
            upgraded = await facade._maybe_upgrade_post(p, upgrade_hq=True)
            await self._send_post(chat_id, upgraded)

    async def _send_story_by_link(
        self,
        chat_id: int,
        facade: OsintFacade,
        username: str,
        story_pk: str | None,
    ) -> None:
        stories = await facade.user_stories(username)
        chosen = [s for s in stories if story_pk is None or s.pk == story_pk]
        if not chosen:
            await self.send_message(
                chat_id,
                f"استوری درخواستی برای @{username} یافت نشد (ممکن است منقضی شده باشد).",
            )
            return
        for s in chosen[:10]:
            ts_str = format_timestamp(s.taken_at, calendar="jalali", fa_digits=True)
            await self.send_cdn_media(
                chat_id,
                s.media_url,
                filename=f"{username}_story_{s.pk}",
                caption=f"استوری @{username} · {ts_str}",
            )

    async def _cmd_stories(self, chat_id: int, facade: OsintFacade, text: str) -> None:
        parts = text.split()
        if len(parts) < 2:
            await self.send_message(chat_id, "مثال: /stories natgeo")
            return
        username = _validate_username(parts[1].lstrip("@").strip())
        stories = await facade.user_stories(username)
        if not stories:
            await self.send_message(chat_id, f"@{username} در حال حاضر استوری فعالی ندارد.")
            return
        for s in stories[:10]:
            ts_str = format_timestamp(s.taken_at, calendar="jalali", fa_digits=True)
            await self.send_cdn_media(
                chat_id,
                s.media_url,
                filename=f"{username}_story_{s.pk}",
                caption=f"استوری @{username} · {ts_str}",
            )

    async def _cmd_excel(self, chat_id: int, facade: OsintFacade, text: str) -> None:
        parts = text.split()
        if len(parts) < 2:
            await self.send_message(chat_id, "مثال: /excel natgeo")
            return
        username = _validate_username(parts[1].lstrip("@").strip())
        posts = await facade.user_posts(username, limit=25)
        rows = [_post_to_flat_row(p) for p in posts]
        buf = io.BytesIO()
        to_excel(rows, command="posts", target=username, dest=buf, lang="fa", calendar="jalali")
        await self._tg_call(
            "sendDocument",
            data={"chat_id": str(chat_id), "caption": f"گزارش اکسل فارسی @{username}"},
            files={
                "document": (
                    f"{username}_posts.xlsx",
                    buf.getvalue(),
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
        )

    async def _cmd_watch(self, chat_id: int, text: str) -> None:
        parts = text.split()
        if len(parts) < 2:
            await self.send_message(chat_id, "مثال: /watch natgeo 10")
            return
        username = _validate_username(parts[1].lstrip("@").strip()).lower()
        minutes = 5
        if len(parts) >= 3 and parts[2].isdigit():
            minutes = max(5, min(1440, int(parts[2])))
        reg = await self.history.register_watch_async(
            username,
            minutes * 60,
            max_watches=self.config.max_watches,
        )
        if reg.kind == "full":
            await self.send_message(chat_id, "ظرفیت پایش هم‌زمان تکمیل است.")
            return
        if self.daemon is not None:
            self.daemon.request_reconcile()
        await self.send_message(
            chat_id,
            f"پایش @{username} هر {to_persian_digits(str(minutes))} دقیقه ثبت شد.",
        )

    async def _cmd_unwatch(self, chat_id: int, text: str) -> None:
        parts = text.split()
        if len(parts) < 2:
            await self.send_message(chat_id, "مثال: /unwatch natgeo")
            return
        username = _validate_username(parts[1].lstrip("@").strip()).lower()
        removed = await self.history.delete_watch_async(username)
        if self.daemon is not None:
            self.daemon.request_reconcile()
        msg = f"پایش @{username} متوقف و حذف شد." if removed else f"@{username} در فهرست پایش نبود."
        await self.send_message(chat_id, msg)

    async def _cmd_watching(self, chat_id: int) -> None:
        specs = await self.history.list_watches_async()
        if not specs:
            await self.send_message(chat_id, "هیچ پیجی در حال پایش نیست.")
            return
        lines = ["فهرست پایش‌های فعال:"]
        for s in specs:
            mins = to_persian_digits(str(round(s.interval_seconds / 60)))
            last_str = format_timestamp(s.last_ok, calendar="jalali", fa_digits=True)
            lines.append(f"• @{s.user} · هر {mins} دقیقه · آخرین بررسی: {last_str}")
        await self.send_message(chat_id, "\n".join(lines))

    async def _handle_callback(self, cb: dict[str, Any]) -> None:
        cb_id = cb.get("id")
        msg = cb.get("message") or {}
        chat_id = (msg.get("chat") or {}).get("id")
        data = str(cb.get("data") or "")
        if cb_id:
            with contextlib.suppress(Exception):
                await self._tg_call("answerCallbackQuery", json_body={"callback_query_id": cb_id})
        if not isinstance(chat_id, int) or not self.auth.is_authorized(chat_id) or ":" not in data:
            return
        action, target = data.split(":", 1)
        if action == "watch":
            await self._cmd_watch(chat_id, f"/watch {target} 5")
            return
        facade = await self._ensure_facade()
        if facade is None:
            await self.send_message(chat_id, "اتصال اینستاگرام تنظیم نشده است.")
            return
        try:
            if action == "posts":
                await self._cmd_posts(chat_id, facade, f"/posts {target} 3")
            elif action == "stories":
                await self._cmd_stories(chat_id, facade, f"/stories {target}")
            elif action == "excel":
                await self._cmd_excel(chat_id, facade, f"/excel {target}")
        except BackendError as exc:
            await self.send_message(chat_id, f"خطا: {redact_secrets(str(exc))}")

    async def poll_once(self) -> int:
        updates = await self._tg_call(
            "getUpdates",
            json_body={
                "offset": self._offset,
                "timeout": 25,
                "allowed_updates": ["message", "callback_query"],
            },
        )
        if not isinstance(updates, list):
            return 0
        for upd in updates:
            uid = upd.get("update_id")
            if isinstance(uid, int):
                self._offset = max(self._offset, uid + 1)
            await self.process_update(upd)
        return len(updates)

    async def run(self, stop_event: asyncio.Event) -> None:
        await self.start_daemon(stop_event)
        while not stop_event.is_set():
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                _logger.warning(
                    "telegram poll error: %s: %s",
                    type(exc).__name__,
                    redact_secrets(str(exc)),
                )
                await asyncio.sleep(3.0)

    async def aclose(self) -> None:
        if self.daemon is not None:
            with contextlib.suppress(Exception):
                await self.daemon.stop()
        if self._daemon_task is not None:
            self._daemon_task.cancel()
            with contextlib.suppress(BaseException):
                await self._daemon_task
        if self.manager is not None:
            with contextlib.suppress(Exception):
                await self.manager.cancel_all()
            if self.manager.executor_acquired:
                with contextlib.suppress(Exception):
                    self.manager.release_executor()
        if self._owns_facade and self.facade is not None:
            with contextlib.suppress(Exception):
                await self.facade.backend.aclose()
        if self._owns_facade:
            with contextlib.suppress(Exception):
                self.history.close()
        if self._owns_cdn_client:
            with contextlib.suppress(Exception):
                await self.cdn_client.aclose()
        if self._owns_tg_client:
            with contextlib.suppress(Exception):
                await self.tg_client.aclose()


async def _run_bot_main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    cfg = load_config()
    runner = TelegramBotRunner(config=cfg)
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop_event.set)
    try:
        await runner.run(stop_event)
    finally:
        await runner.aclose()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run insto Telegram bot & Watch daemon")
    parser.parse_args(argv)
    asyncio.run(_run_bot_main())


if __name__ == "__main__":
    main()
