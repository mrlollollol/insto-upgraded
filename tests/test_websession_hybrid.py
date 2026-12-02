"""Tests for Phase 5: Independent WebSessionBackend and HybridBackend."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from insto.backends.hybrid import HybridBackend
from insto.backends.websession import (
    WebSessionBackend,
    parse_cookie_input,
    shortcode_to_pk,
)
from insto.cli import _build_backend
from insto.config import Config, load_config
from insto.exceptions import AuthInvalid, Banned, ProfileNotFound, RateLimited
from insto.models import Post, Profile
from tests.fakes import FakeBackend


def test_parse_cookie_input_and_shortcode_pk() -> None:
    assert parse_cookie_input(None) == {}
    assert parse_cookie_input("abc123token") == {"sessionid": "abc123token"}
    assert parse_cookie_input("1152522465%3Asecret%3A28") == {
        "sessionid": "1152522465%3Asecret%3A28",
        "ds_user_id": "1152522465",
    }
    parsed = parse_cookie_input("Cookie: csrftoken=csrf999; sessionid=sess888; ds_user_id=42")
    assert parsed == {"csrftoken": "csrf999", "sessionid": "sess888", "ds_user_id": "42"}
    assert shortcode_to_pk("B") == "1"
    assert shortcode_to_pk("BA") == "64"


async def test_websession_authenticated_endpoints_and_hq_mapping() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v1/users/web_profile_info/":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "user": {
                            "id": "42",
                            "username": "alice",
                            "full_name": "Alice",
                            "biography": "bio",
                            "is_private": False,
                            "is_verified": True,
                            "profile_pic_url_hd": "https://cdn.example/hd.jpg",
                            "edge_followed_by": {"count": 1500},
                            "edge_follow": {"count": 200},
                            "edge_owner_to_timeline_media": {"count": 12},
                        }
                    }
                },
            )
        if path == "/api/v1/feed/user/42/":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "pk": "901",
                            "code": "P901",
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
                    ],
                    "more_available": False,
                },
            )
        if path == "/api/v1/feed/reels_media/":
            rid = request.url.params.get("reel_ids", "")
            return httpx.Response(
                200,
                json={
                    "reels": {
                        rid: {
                            "items": [
                                {
                                    "pk": "701",
                                    "taken_at": 1714210800,
                                    "media_type": 1,
                                    "image_versions2": {
                                        "candidates": [
                                            {
                                                "url": "https://cdn.example/st_hq.jpg",
                                                "width": 1080,
                                                "height": 1920,
                                            }
                                        ]
                                    },
                                }
                            ]
                        }
                    }
                },
            )
        if path == "/api/v1/media/64/info/":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "pk": "64",
                            "code": "BA",
                            "taken_at": 1714210800,
                            "media_type": 2,
                            "video_versions": [
                                {
                                    "url": "https://cdn.example/vid_1080.mp4",
                                    "width": 1080,
                                    "height": 1920,
                                }
                            ],
                        }
                    ]
                },
            )
        if path == "/api/v1/friendships/42/followers/":
            return httpx.Response(
                200,
                json={
                    "users": [{"pk": "55", "username": "follower1", "full_name": "F1"}],
                    "more_available": False,
                },
            )
        return httpx.Response(404)

    client = httpx.AsyncClient(
        base_url="https://www.instagram.com",
        transport=httpx.MockTransport(handler),
    )
    backend = WebSessionBackend(
        cookie="sessionid=test_sess; csrftoken=c1",
        client=client,
        min_delay=0.0,
    )
    try:
        prof = await backend.get_profile_by_username("alice")
        assert prof.pk == "42"
        assert prof.follower_count == 1500
        assert prof.avatar_url == "https://cdn.example/hd.jpg"

        posts = [p async for p in backend.iter_user_posts("42", limit=5)]
        assert posts[0].media_urls == ["https://cdn.example/orig.jpg"]

        stories = [s async for s in backend.iter_user_stories("42")]
        assert stories[0].media_url == "https://cdn.example/st_hq.jpg"

        story_by_url = await backend.get_post_by_ref(
            "https://www.instagram.com/stories/alice/701/"
        )
        assert story_by_url.pk == "701"
        assert story_by_url.media_urls == ["https://cdn.example/st_hq.jpg"]

        post = await backend.get_post_by_ref("https://www.instagram.com/reel/BA/")
        assert post.media_urls == ["https://cdn.example/vid_1080.mp4"]

        followers = [u async for u in backend.iter_user_followers("42")]
        assert followers[0].username == "follower1"
    finally:
        await backend.aclose()
        await client.aclose()


async def test_websession_guest_embed_and_error_mapping() -> None:
    gql_blob = json.dumps(
        {
            "shortcode_media": {
                "id": "123",
                "shortcode": "BA",
                "taken_at_timestamp": 1714210800,
                "__typename": "GraphImage",
                "display_url": "https://cdn.example/embed_orig.jpg",
            }
        }
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/p/BA/embed/captioned/":
            html = f'<html><script>"gql_data":{gql_blob},"other":1</script></html>'
            return httpx.Response(200, text=html)
        if request.url.path == "/api/v1/users/web_profile_info/":
            uname = request.url.params.get("username")
            if uname == "rl":
                return httpx.Response(429, headers={"retry-after": "15"})
            if uname == "chal":
                return httpx.Response(200, json={"message": "challenge_required"})
            if uname == "unauth":
                return httpx.Response(401)
        return httpx.Response(404)

    client = httpx.AsyncClient(
        base_url="https://www.instagram.com",
        transport=httpx.MockTransport(handler),
    )
    guest = WebSessionBackend(cookie=None, client=client, min_delay=0.0)
    try:
        post = await guest.get_post_by_ref("https://www.instagram.com/p/BA/")
        assert post.media_urls == ["https://cdn.example/embed_orig.jpg"]

        with pytest.raises(RateLimited):
            await guest.get_profile_by_username("rl")
        with pytest.raises(Banned):
            await guest.get_profile_by_username("chal")
        with pytest.raises(AuthInvalid):
            await guest.get_profile_by_username("unauth")
        with pytest.raises(ProfileNotFound):
            await guest.get_profile_by_username("missing")
    finally:
        await guest.aclose()
        await client.aclose()


async def test_hybrid_backend_fallback_and_non_fallback() -> None:
    class _FailingPrimary(FakeBackend):
        async def get_profile_by_username(self, username: str) -> Profile:
            if username == "missing":
                raise ProfileNotFound(username)
            raise RateLimited(retry_after=10.0)

        async def iter_user_posts(self, pk: str, *, limit: int | None = None) -> Any:
            raise AuthInvalid("expired")
            yield  # pragma: no cover

    primary = _FailingPrimary()
    fallback = FakeBackend()
    fallback.profiles["42"] = Profile(pk="42", username="alice", access="public")
    fallback.posts["42"] = [
        Post(pk="p1", code="C1", taken_at=1714210800, media_type="image", owner_username="alice")
    ]
    hybrid = HybridBackend(primary=primary, fallback=fallback)
    try:
        with pytest.raises(ProfileNotFound):
            await hybrid.get_profile_by_username("missing")

        prof = await hybrid.get_profile_by_username("alice")
        assert prof.pk == "42"

        posts = [p async for p in hybrid.iter_user_posts("42", limit=5)]
        assert len(posts) == 1
    finally:
        await hybrid.aclose()


async def test_config_and_build_backend_websession_hybrid(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from insto.backends.hybrid import HybridBackend as LiveHybridBackend
    from insto.backends.websession import WebSessionBackend as LiveWebSessionBackend

    monkeypatch.setenv("INSTO_HOME", str(tmp_path))
    monkeypatch.setenv("INSTO_BACKEND", "websession")
    monkeypatch.setenv("INSTO_WEBSESSION_COOKIE", "sessionid=abc")
    cfg = load_config(toml_data={})
    assert cfg.backend == "websession"
    assert cfg.websession_cookie == "sessionid=abc"
    b1 = _build_backend(cfg)
    assert isinstance(b1, LiveWebSessionBackend)
    await b1.aclose()

    monkeypatch.setenv("INSTO_BACKEND", "hybrid")
    cfg_hyb = Config(backend="hybrid", hiker_token="tok", websession_cookie="sessionid=abc")
    b2 = _build_backend(cfg_hyb)
    assert isinstance(b2, LiveHybridBackend)
    await b2.aclose()


async def test_websession_graphql_fallback_on_rest_429() -> None:
    from urllib.parse import parse_qs

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v1/users/web_profile_info/":
            return httpx.Response(429, text="")
        if path == "/api/v1/feed/reels_media/":
            return httpx.Response(500, json={"status": "fail"})
        if path == "/api/graphql":
            form = parse_qs(request.content.decode("utf-8"))
            fn = (form.get("fb_api_req_friendly_name") or [""])[0]
            if fn == "PolarisAPITopsearchQuery":
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "xdt_api__v1__fbsearch__topsearch_connection": {
                                "users": [{"user": {"pk": "25025320", "username": "instagram"}}]
                            }
                        }
                    },
                )
            if fn == "PolarisProfilePageContentQuery":
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "user": {
                                "pk": "25025320",
                                "username": "instagram",
                                "full_name": "Instagram",
                                "follower_count": 680_000_000,
                                "following_count": 180,
                                "media_count": 8000,
                                "is_private": False,
                                "is_verified": True,
                                "hd_profile_pic_url_info": {"url": "https://cdn.example/ig_hd.jpg"},
                            }
                        }
                    },
                )
            if fn == "PolarisProfilePostsTabContentQuery_connection":
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "xdt_api__v1__feed__user_timeline_graphql_connection": {
                                "edges": [
                                    {
                                        "node": {
                                            "pk": "9001",
                                            "code": "C9001",
                                            "taken_at": 1714210800,
                                            "media_type": 1,
                                            "image_versions2": {
                                                "candidates": [
                                                    {
                                                        "url": "https://cdn.example/gql_p.jpg",
                                                        "width": 1080,
                                                        "height": 1350,
                                                    }
                                                ]
                                            },
                                        }
                                    }
                                ],
                                "page_info": {"has_next_page": False, "end_cursor": None},
                            }
                        }
                    },
                )
            if fn == "PolarisStoriesV3ReelPageStandaloneQuery":
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "xdt_api__v1__feed__reels_media": {
                                "reels_media": [
                                    {
                                        "id": "25025320",
                                        "items": [
                                            {
                                                "id": "8801_25025320",
                                                "taken_at": 1714210800,
                                                "media_type": 1,
                                                "image_versions2": {
                                                    "candidates": [
                                                        {
                                                            "url": "https://cdn.example/st.jpg",
                                                            "width": 1080,
                                                            "height": 1920,
                                                        }
                                                    ]
                                                },
                                            }
                                        ],
                                    }
                                ]
                            }
                        }
                    },
                )
        return httpx.Response(404)

    client = httpx.AsyncClient(
        base_url="https://www.instagram.com",
        transport=httpx.MockTransport(handler),
    )
    backend = WebSessionBackend(
        cookie="25025320%3Atest%3A28",
        client=client,
        min_delay=0.0,
    )
    try:
        prof = await backend.get_profile_by_username("instagram")
        assert prof.pk == "25025320"
        assert prof.follower_count == 680_000_000
        assert prof.avatar_url == "https://cdn.example/ig_hd.jpg"

        posts = [p async for p in backend.iter_user_posts("25025320", limit=3)]
        assert len(posts) == 1
        assert posts[0].media_urls == ["https://cdn.example/gql_p.jpg"]

        stories = [s async for s in backend.iter_user_stories("25025320", limit=3)]
        assert len(stories) == 1
        assert stories[0].pk == "8801"
        assert stories[0].media_url == "https://cdn.example/st.jpg"
    finally:
        await backend.aclose()
        await client.aclose()
