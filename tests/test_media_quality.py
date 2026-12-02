"""Tests for Phase 1 high-resolution media selection and smart download features."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import hikerapi
import httpx
import pytest

from insto.backends._aiograpi_map import (
    map_highlight as aio_map_highlight,
)
from insto.backends._aiograpi_map import (
    map_highlight_item as aio_map_highlight_item,
)
from insto.backends._aiograpi_map import (
    map_post as aio_map_post,
)
from insto.backends._aiograpi_map import (
    map_profile as aio_map_profile,
)
from insto.backends._aiograpi_map import (
    map_story as aio_map_story,
)
from insto.backends._hiker_map import (
    map_highlight as hiker_map_highlight,
)
from insto.backends._hiker_map import (
    map_highlight_item as hiker_map_highlight_item,
)
from insto.backends._hiker_map import (
    map_post as hiker_map_post,
)
from insto.backends._hiker_map import (
    map_profile as hiker_map_profile,
)
from insto.backends._hiker_map import (
    map_story as hiker_map_story,
)
from insto.backends._retry import with_retry
from insto.backends.hiker import HikerBackend
from insto.config import Config, load_config
from insto.exceptions import PostNotFound
from insto.media_quality import (
    pick_best_avatar_url,
    pick_best_image_url,
    pick_best_video_url,
    pick_post_media_urls,
)
from insto.models import Post, Profile
from insto.service.facade import OsintFacade
from insto.service.history import HistoryStore
from tests.fakes import FakeBackend

CDN_HOST = "scontent-iad3-1.cdninstagram.com"
JPEG_MAGIC = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"


def _pad(magic: bytes, size: int = 1024) -> bytes:
    return magic + b"\x00" * (size - len(magic))


# ---- media_quality unit tests ----------------------------------------------


def test_pick_best_image_prefers_largest_area_over_thumbnail() -> None:
    payload = {
        "thumbnail_url": "https://cdn.example/thumb_150.jpg",
        "image_versions2": {
            "candidates": [
                {"url": "https://cdn.example/640.jpg", "width": 640, "height": 640},
                {"url": "https://cdn.example/1440.jpg", "width": 1440, "height": 1800},
                {"url": "https://cdn.example/1080.jpg", "width": 1080, "height": 1350},
            ]
        },
    }
    assert pick_best_image_url(payload) == "https://cdn.example/1440.jpg"


def test_pick_best_image_supports_aiograpi_object_and_display_resources() -> None:
    obj = SimpleNamespace(
        thumbnail_url="https://cdn.example/thumb.jpg",
        image_versions2=SimpleNamespace(
            items=[
                SimpleNamespace(url="https://cdn.example/small.jpg", width=480, height=480),
                SimpleNamespace(url="https://cdn.example/orig.jpg", width=1080, height=1920),
            ]
        ),
    )
    assert pick_best_image_url(obj) == "https://cdn.example/orig.jpg"

    gql = {
        "thumbnail_url": "https://cdn.example/thumb.jpg",
        "display_resources": [
            {"src": "https://cdn.example/640.jpg", "config_width": 640, "config_height": 640},
            {"src": "https://cdn.example/1080.jpg", "config_width": 1080, "config_height": 1080},
        ],
    }
    assert pick_best_image_url(gql) == "https://cdn.example/1080.jpg"


def test_pick_best_video_prefers_highest_resolution_and_primary_type() -> None:
    payload = {
        "video_url": "https://cdn.example/fallback.mp4",
        "video_versions": [
            {"url": "https://cdn.example/720.mp4", "width": 720, "height": 1280, "type": 102},
            {"url": "https://cdn.example/1080_a.mp4", "width": 1080, "height": 1920, "type": 103},
            {"url": "https://cdn.example/1080_m.mp4", "width": 1080, "height": 1920, "type": 101},
        ],
    }
    assert pick_best_video_url(payload) == "https://cdn.example/1080_m.mp4"


def test_pick_best_avatar_prefers_hd_info_and_versions() -> None:
    p1 = {
        "profile_pic_url": "https://cdn.example/s150.jpg",
        "profile_pic_url_hd": "https://cdn.example/hd320.jpg",
        "hd_profile_pic_url_info": {
            "url": "https://cdn.example/orig1080.jpg",
            "width": 1080,
            "height": 1080,
        },
    }
    assert pick_best_avatar_url(p1) == "https://cdn.example/orig1080.jpg"

    p2 = {
        "profile_pic_url": "https://cdn.example/s150.jpg",
        "hd_profile_pic_versions": [
            {"url": "https://cdn.example/320.jpg", "width": 320, "height": 320},
            {"url": "https://cdn.example/640.jpg", "width": 640, "height": 640},
        ],
    }
    assert pick_best_avatar_url(p2) == "https://cdn.example/640.jpg"


def test_hiker_v2_carousel_story_highlight_map_highest_resolution() -> None:
    prof = hiker_map_profile(
        {
            "pk": "1",
            "username": "ali",
            "profile_pic_url": "https://cdn.example/s.jpg",
            "hd_profile_pic_url_info": {"url": "https://cdn.example/hd_info.jpg"},
        }
    )
    assert prof.avatar_url == "https://cdn.example/hd_info.jpg"

    carousel = {
        "pk": "9001",
        "code": "HQCAR1",
        "taken_at": 1714210800,
        "media_type": 8,
        "caption": {"text": "تست کپشن"},
        "carousel_media": [
            {
                "media_type": 1,
                "thumbnail_url": "https://cdn.example/c1_thumb.jpg",
                "image_versions2": {
                    "candidates": [
                        {"url": "https://cdn.example/c1_640.jpg", "width": 640, "height": 800},
                        {"url": "https://cdn.example/c1_1440.jpg", "width": 1440, "height": 1800},
                    ]
                },
            },
            {
                "media_type": 2,
                "video_versions": [
                    {"url": "https://cdn.example/c2_480.mp4", "width": 480, "height": 600},
                    {"url": "https://cdn.example/c2_1080.mp4", "width": 1080, "height": 1350},
                ],
            },
        ],
    }
    post = hiker_map_post(carousel)
    assert post.caption == "تست کپشن"
    assert post.media_urls == [
        "https://cdn.example/c1_1440.jpg",
        "https://cdn.example/c2_1080.mp4",
    ]

    story = hiker_map_story(
        {
            "pk": "9002",
            "taken_at": 1714210800,
            "media_type": 1,
            "image_versions2": {
                "candidates": [
                    {"url": "https://cdn.example/s_low.jpg", "width": 320, "height": 568},
                    {"url": "https://cdn.example/s_orig.jpg", "width": 1080, "height": 1920},
                ]
            },
        }
    )
    assert story.media_url == "https://cdn.example/s_orig.jpg"

    hl = hiker_map_highlight(
        {
            "pk": "highlight:1",
            "title": "Trips",
            "cover_media": {
                "cropped_image_version": {"url": "https://cdn.example/crop.jpg"},
                "full_image_version": {"url": "https://cdn.example/full.jpg"},
            },
        }
    )
    assert hl.cover_url == "https://cdn.example/full.jpg"

    hl_item = hiker_map_highlight_item(
        {
            "pk": "9003",
            "taken_at": 1714210800,
            "media_type": 2,
            "video_versions": [
                {"url": "https://cdn.example/hi_hq.mp4", "width": 1080, "height": 1920, "type": 101}
            ],
        },
        highlight_pk="highlight:1",
    )
    assert hl_item.media_url == "https://cdn.example/hi_hq.mp4"


def test_aiograpi_mappers_pick_highest_resolution() -> None:
    user = SimpleNamespace(
        pk=1,
        username="u",
        hd_profile_pic_url_info=SimpleNamespace(url="https://cdn.example/hd_avatar.jpg"),
        profile_pic_url="https://cdn.example/low_avatar.jpg",
    )
    assert aio_map_profile(user).avatar_url == "https://cdn.example/hd_avatar.jpg"

    media = SimpleNamespace(
        pk=10,
        code="C1",
        taken_at=1714210800,
        media_type=8,
        resources=[
            SimpleNamespace(
                media_type=1,
                image_versions2=SimpleNamespace(
                    items=[
                        SimpleNamespace(
                            url="https://cdn.example/r_sm.jpg", width=320, height=320
                        ),
                        SimpleNamespace(
                            url="https://cdn.example/r_lg.jpg", width=1440, height=1440
                        ),
                    ]
                ),
                thumbnail_url="https://cdn.example/r_thumb.jpg",
            )
        ],
    )
    assert aio_map_post(media).media_urls == ["https://cdn.example/r_lg.jpg"]
    assert pick_post_media_urls(media, "carousel") == ["https://cdn.example/r_lg.jpg"]

    story = SimpleNamespace(
        pk=11,
        taken_at=1714210800,
        media_type=1,
        image_versions2=SimpleNamespace(
            items=[SimpleNamespace(url="https://cdn.example/st_orig.jpg", width=1080, height=1920)]
        ),
        thumbnail_url="https://cdn.example/st_thumb.jpg",
    )
    assert aio_map_story(story).media_url == "https://cdn.example/st_orig.jpg"
    assert (
        aio_map_highlight_item(story, highlight_pk="h:1").media_url
        == "https://cdn.example/st_orig.jpg"
    )

    hl = SimpleNamespace(
        pk="h:1",
        title="H",
        cover_media={"full_image_version": {"url": "https://cdn.example/hl_full.jpg"}},
    )
    assert aio_map_highlight(hl).cover_url == "https://cdn.example/hl_full.jpg"


# ---- HikerBackend.get_post_v2 + Facade download features -------------------


async def test_hiker_get_post_v2_unwraps_media_or_ad() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/v2/media/info/by/id" in url and "id=555" in url:
            return httpx.Response(
                200,
                json={
                    "media_or_ad": {
                        "pk": "555",
                        "code": "HQ555",
                        "taken_at": 1714210800,
                        "media_type": 1,
                        "thumbnail_url": "https://cdn.example/low.jpg",
                        "image_versions2": {
                            "candidates": [
                                {
                                    "url": "https://cdn.example/orig.jpg",
                                    "width": 1440,
                                    "height": 1800,
                                }
                            ]
                        },
                    }
                },
            )
        return httpx.Response(404)

    async def _no_sleep(_: float) -> None:
        return None

    sdk = hikerapi.AsyncClient(token="test", timeout=5.0)
    new_client = httpx.AsyncClient(base_url=sdk._url, transport=httpx.MockTransport(handler))
    new_client.headers.update(sdk._headers)
    sdk._client = new_client
    backend = HikerBackend(
        client=sdk,
        retry_decorator=with_retry(max_attempts=1, sleep=_no_sleep),
    )
    try:
        post = await backend.get_post_v2("555")
        assert post.media_urls == ["https://cdn.example/orig.jpg"]
        with pytest.raises(PostNotFound):
            await backend.get_post_v2("404")
    finally:
        await backend.aclose()


async def test_facade_skip_existing_save_meta_and_hq_upgrade(tmp_path: Path) -> None:
    class _UpgradingBackend(FakeBackend):
        async def get_post_v2(self, pk: str) -> Post:
            return Post(
                pk=pk,
                code="C1",
                taken_at=1714210800,
                media_type="image",
                caption="کپشن فارسی #تست",
                media_urls=[f"https://{CDN_HOST}/hq_{pk}.jpg"],
                owner_username="alice",
            )

    calls: list[str] = []
    body = _pad(JPEG_MAGIC)

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, headers={"content-type": "image/jpeg"}, content=body)

    cfg = Config(output_dir=tmp_path / "out", db_path=tmp_path / "store.db")
    history = HistoryStore(cfg.db_path)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
    facade = OsintFacade(
        backend=_UpgradingBackend(),
        history=history,
        config=cfg,
        cdn_client=client,
    )
    low_post = Post(
        pk="777",
        code="C1",
        taken_at=1714210800,
        media_type="image",
        caption="کپشن فارسی #تست",
        media_urls=[f"https://{CDN_HOST}/thumb_777.jpg"],
        owner_username="alice",
    )
    try:
        paths1 = await facade.download_post_media(
            low_post,
            skip_existing=True,
            save_metadata=True,
            upgrade_hq=True,
        )
        assert len(paths1) == 1
        assert calls == [f"https://{CDN_HOST}/hq_777.jpg"]
        meta_path = paths1[0].with_name("777.meta.json")
        assert meta_path.is_file()
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        assert meta["caption"] == "کپشن فارسی #تست"

        # Second download with skip_existing=True must not hit CDN again.
        paths2 = await facade.download_post_media(
            low_post,
            skip_existing=True,
            save_metadata=False,
            upgrade_hq=True,
        )
        assert paths2 == paths1
        assert len(calls) == 1

        # Concurrent multi-post download preserves order.
        p_a = Post(
            pk="801",
            code="A",
            taken_at=1714210800,
            media_type="image",
            media_urls=[f"https://{CDN_HOST}/a.jpg"],
            owner_username="alice",
        )
        p_b = Post(
            pk="802",
            code="B",
            taken_at=1714210801,
            media_type="image",
            media_urls=[f"https://{CDN_HOST}/b.jpg"],
            owner_username="alice",
        )
        batch_paths = await facade.download_posts_media([p_a, p_b], concurrency=2)
        assert [p.name for p in batch_paths] == ["801.jpg", "802.jpg"]
    finally:
        await facade.aclose()
        history.close()


def test_config_downloads_env_and_toml(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("INSTO_HOME", str(tmp_path))
    monkeypatch.setenv("INSTO_SKIP_EXISTING", "true")
    monkeypatch.setenv("INSTO_DOWNLOAD_CONCURRENCY", "6")
    cfg = load_config(
        toml_data={
            "downloads": {
                "save_metadata": True,
                "hq_upgrade": True,
            }
        }
    )
    assert cfg.skip_existing is True
    assert cfg.save_metadata is True
    assert cfg.download_concurrency == 6
    assert cfg.hq_media_upgrade is True
    assert isinstance(Profile(pk="1", username="u", access="public"), Profile)


def test_pick_best_image_prefers_unscaled_over_p480_or_crop_tie() -> None:
    from insto.media_quality import pick_best_image_url

    payload = {
        "image_versions2": {
            "candidates": [
                {
                    "url": "https://cdn.example/img.jpg?stp=dst-jpg_e35_p480x480_tt6",
                    "width": 0,
                    "height": 0,
                },
                {
                    "url": "https://cdn.example/img.jpg?stp=dst-jpg_e35_tt6",
                    "width": 0,
                    "height": 0,
                },
            ]
        }
    }
    assert pick_best_image_url(payload) == "https://cdn.example/img.jpg?stp=dst-jpg_e35_tt6"
