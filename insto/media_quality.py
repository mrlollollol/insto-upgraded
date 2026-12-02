"""Highest-resolution media URL extraction across HikerAPI and aiograpi payloads.

Provides one uniform selector layer that accepts either raw ``dict`` payloads
(HikerAPI v1/v2, GraphQL) or Pydantic/attribute objects (aiograpi), preferring:

- Images: ``image_versions2.candidates`` (largest ``width * height``) ->
  ``display_resources`` / ``thumbnail_resources`` -> ``display_url`` ->
  ``thumbnail_url``.
- Videos: ``video_versions`` (largest ``width * height``, preferring primary
  stream type) -> ``video_url``.
- Avatars: ``hd_profile_pic_url_info.url`` -> ``hd_profile_pic_versions``
  (largest ``width * height``) -> ``profile_pic_url_hd`` -> ``profile_pic_url``.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

_RESIZED_STP_RE = re.compile(
    r"(?:^|[?&/_])(?:stp=[^&]*(?:_[ps]\d+x\d+|c\d+\.\d+\.\d+)|[ps]\d+x\d+/)"
)


def _is_unscaled_url(url: str) -> int:
    """Return 1 for unscaled/uncropped CDN URLs (e.g. ``dst-jpg_e35_tt6``), else 0."""
    return 0 if _RESIZED_STP_RE.search(url) else 1


def _field(obj: Any, name: str) -> Any:
    """Read ``obj[name]`` for mappings or ``getattr(obj, name, None)`` otherwise."""
    if obj is None:
        return None
    if isinstance(obj, Mapping):
        return obj.get(name)
    return getattr(obj, name, None)


def _opt_str(value: Any) -> str | None:
    if value is None:
        return None
    s = str(value).strip()
    return s or None


def _int_or_zero(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _pick_best_candidate(
    candidates: Iterable[Any],
    *,
    url_keys: tuple[str, ...] = ("url", "src"),
    width_keys: tuple[str, ...] = ("width", "config_width"),
    height_keys: tuple[str, ...] = ("height", "config_height"),
    prefer_lowest_type: bool = False,
) -> str | None:
    """Pick the URL with highest pixel area (``width * height``) from candidates."""
    best_score: tuple[int, int, int, int, int] | None = None
    best_url: str | None = None
    for item in candidates:
        url: str | None = None
        for key in url_keys:
            url = _opt_str(_field(item, key))
            if url is not None:
                break
        if url is None:
            continue
        width = max(_int_or_zero(_field(item, k)) for k in width_keys)
        height = max(_int_or_zero(_field(item, k)) for k in height_keys)
        area = width * height if (width > 0 and height > 0) else max(width, height)
        unscaled = _is_unscaled_url(url)
        type_rank = -_int_or_zero(_field(item, "type") or 999) if prefer_lowest_type else 0
        score = (area, width, height, unscaled, type_rank)
        if best_score is None or score > best_score:
            best_score = score
            best_url = url
    return best_url


def _image_candidates(obj: Any) -> list[Any]:
    """Extract candidate dicts/objects from ``image_versions2`` if present."""
    ivs = _field(obj, "image_versions2")
    if ivs is None:
        return []
    candidates = _field(ivs, "candidates")
    if candidates is None:
        candidates = _field(ivs, "items")
    if isinstance(candidates, list):
        return candidates
    if isinstance(candidates, tuple):
        return list(candidates)
    return []


def pick_best_image_url(obj: Any) -> str | None:
    """Return the highest-resolution image URL available on ``obj``."""
    candidates = _image_candidates(obj)
    if candidates:
        best = _pick_best_candidate(candidates)
        if best is not None:
            return best

    for res_key in ("display_resources", "thumbnail_resources"):
        resources = _field(obj, res_key)
        if isinstance(resources, (list, tuple)) and resources:
            best = _pick_best_candidate(resources)
            if best is not None:
                return best

    for fallback_key in ("display_url", "thumbnail_url"):
        val = _opt_str(_field(obj, fallback_key))
        if val is not None:
            return val
    return None


def pick_best_video_url(obj: Any) -> str | None:
    """Return the highest-resolution video URL available on ``obj``."""
    versions = _field(obj, "video_versions")
    if isinstance(versions, (list, tuple)) and versions:
        best = _pick_best_candidate(versions, prefer_lowest_type=True)
        if best is not None:
            return best
    return _opt_str(_field(obj, "video_url"))


def pick_best_avatar_url(obj: Any) -> str | None:
    """Return the highest-resolution profile avatar URL available on ``obj``."""
    hd_info = _field(obj, "hd_profile_pic_url_info")
    hd_info_url = _opt_str(_field(hd_info, "url")) if hd_info is not None else None
    if hd_info_url is not None:
        return hd_info_url

    hd_versions = _field(obj, "hd_profile_pic_versions")
    if isinstance(hd_versions, (list, tuple)) and hd_versions:
        best = _pick_best_candidate(hd_versions)
        if best is not None:
            return best

    return _opt_str(_field(obj, "profile_pic_url_hd")) or _opt_str(_field(obj, "profile_pic_url"))


def extract_carousel_resources(obj: Any) -> list[Any]:
    """Return carousel items from ``resources`` (v1/aiograpi) or ``carousel_media`` (v2)."""
    for key in ("resources", "carousel_media"):
        items = _field(obj, key)
        if isinstance(items, (list, tuple)) and items:
            return list(items)
    return []


def _is_video_resource(res: Any) -> bool:
    raw_type = _field(res, "media_type")
    if raw_type is not None:
        if isinstance(raw_type, str) and raw_type.lower() == "video":
            return True
        if _int_or_zero(raw_type) == 2:
            return True
    return False


def pick_post_media_urls(obj: Any, media_type: str) -> list[str]:
    """Return canonical highest-quality URLs for a post (image, video, or carousel)."""
    if media_type == "image":
        best = pick_best_image_url(obj)
        return [best] if best is not None else []
    if media_type == "video":
        best = pick_best_video_url(obj)
        return [best] if best is not None else []

    urls: list[str] = []
    for res in extract_carousel_resources(obj):
        if _is_video_resource(res):
            v = pick_best_video_url(res)
            if v is not None:
                urls.append(v)
                continue
        img = pick_best_image_url(res)
        if img is not None:
            urls.append(img)
    return urls


def pick_story_media_url(obj: Any, media_type: str) -> str:
    """Return the highest-quality URL for a story or highlight item."""
    if media_type == "video":
        return pick_best_video_url(obj) or pick_best_image_url(obj) or ""
    return pick_best_image_url(obj) or ""


def pick_highlight_cover_url(obj: Any) -> str | None:
    """Return the highest-resolution highlight cover URL available on ``obj``."""
    cover_media = _field(obj, "cover_media")
    if cover_media is not None:
        for version_key in ("full_image_version", "cropped_image_version"):
            ver = _field(cover_media, version_key)
            url = _opt_str(_field(ver, "url")) if ver is not None else None
            if url is not None:
                return url
        direct = _opt_str(_field(cover_media, "cover_url")) or _opt_str(
            _field(cover_media, "cover_image")
        )
        if direct is not None:
            return direct
    return _opt_str(_field(obj, "cover_url")) or _opt_str(_field(obj, "cover_image"))
