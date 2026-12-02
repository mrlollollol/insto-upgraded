"""Bilingual message catalog (`en` and `fa`) shared by CLI, Web, and Telegram."""

from __future__ import annotations

from typing import Any, Literal

Lang = Literal["en", "fa"]

_MESSAGES: dict[Lang, dict[str, str]] = {
    "en": {
        "yes": "yes",
        "no": "no",
        "pk": "pk",
        "full_name": "full name",
        "access": "access",
        "verified": "verified",
        "private": "private",
        "business": "business",
        "followers": "followers",
        "following": "following",
        "media": "media",
        "biography": "biography",
        "external_url": "external url",
        "public_email": "public email",
        "public_phone": "public phone",
        "category": "category",
        "avatar": "avatar",
        "avatar_open_hint": "open",
        "avatar_propic_hint": "/propic to download",
        "aliases": "aliases",
        "country": "country",
        "created": "created",
        "former_usernames": "former usernames",
        "col_index": "#",
        "col_username": "username",
        "col_full_name": "full name",
        "col_private": "private",
        "col_verified": "verified",
        "col_code": "code",
        "col_type": "type",
        "col_taken_at": "taken_at",
        "col_likes": "likes",
        "col_comments": "comments",
        "col_caption": "caption",
        "highlights": "highlights",
        "items_count": "{count} items",
        "untitled": "(untitled)",
        "key": "key",
        "count": "count",
        "saved_file": "saved {path}",
        "no_items": "@{username} has no {kind}",
        "no_highlights": "@{username} has no highlights",
        "no_stories": "@{username} has no active stories",
        "posts_title": "posts from @{username} (last {count})",
        "reels_title": "reels from @{username} (last {count})",
        "tagged_title": "tagged posts of @{username} (last {count})",
        "reposts_title": "reposts by @{username} (last {count})",
        "access_public": "public",
        "access_private": "private",
        "access_followed": "followed",
        "access_blocked": "blocked",
        "access_deleted": "deleted",
        "media_image": "image",
        "media_video": "video",
        "media_carousel": "carousel",
    },
    "fa": {
        "yes": "بله",
        "no": "خیر",
        "pk": "شناسه (PK)",
        "full_name": "نام کامل",
        "access": "وضعیت دسترسی",
        "verified": "تاییدشده",
        "private": "خصوصی",
        "business": "کسب‌وکار",
        "followers": "دنبال‌کننده‌ها",
        "following": "دنبال‌شونده‌ها",
        "media": "تعداد پست",
        "biography": "بیوگرافی",
        "external_url": "لینک وب‌سایت",
        "public_email": "ایمیل عمومی",
        "public_phone": "تلفن عمومی",
        "category": "دسته‌بندی",
        "avatar": "تصویر پروفایل",
        "avatar_open_hint": "باز کردن",
        "avatar_propic_hint": "دانلود با /propic",
        "aliases": "نام‌های قبلی",
        "country": "کشور",
        "created": "تاریخ ساخت",
        "former_usernames": "نام‌های کاربری پیشین",
        "col_index": "ردیف",
        "col_username": "نام کاربری",
        "col_full_name": "نام کامل",
        "col_private": "خصوصی",
        "col_verified": "تیک آبی",
        "col_code": "کد پست",
        "col_type": "نوع",
        "col_taken_at": "زمان انتشار",
        "col_likes": "لایک",
        "col_comments": "کامنت",
        "col_caption": "کپشن",
        "highlights": "هایلایت‌ها",
        "items_count": "{count} مورد",
        "untitled": "(بدون عنوان)",
        "key": "مقدار",
        "count": "تعداد",
        "saved_file": "ذخیره شد: {path}",
        "no_items": "@{username} موردی در {kind} ندارد",
        "no_highlights": "@{username} هایلایتی ندارد",
        "no_stories": "@{username} استوری فعالی ندارد",
        "posts_title": "پست‌های @{username} (آخرین {count} مورد)",
        "reels_title": "ریلزهای @{username} (آخرین {count} مورد)",
        "tagged_title": "پست‌های تگ‌شده @{username} (آخرین {count} مورد)",
        "reposts_title": "بازنشرهای @{username} (آخرین {count} مورد)",
        "access_public": "عمومی",
        "access_private": "خصوصی",
        "access_followed": "دنبال‌شده",
        "access_blocked": "مسدود",
        "access_deleted": "حذف‌شده",
        "media_image": "تصویر",
        "media_video": "ویدئو",
        "media_carousel": "آلبوم",
    },
}


def normalize_lang(value: Any, *, default: Lang = "en") -> Lang:
    if isinstance(value, str):
        norm = value.strip().lower()
        if norm == "fa":
            return "fa"
        if norm == "en":
            return "en"
    return default


def t(key: str, lang: Lang = "en", **kwargs: Any) -> str:
    """Translate ``key`` for ``lang``, falling back to English then ``key``."""
    table = _MESSAGES.get(lang) or _MESSAGES["en"]
    template = table.get(key) or _MESSAGES["en"].get(key) or key
    if kwargs:
        return template.format(**kwargs)
    return template
