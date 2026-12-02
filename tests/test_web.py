"""Tests for Phase 3: FastAPI web dashboard, auth, CSRF, rate-limit, and HMAC streaming."""

from __future__ import annotations

import io
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from insto.config import Config
from insto.exceptions import BackendError
from insto.models import Highlight, HighlightItem, Post, Profile, Story
from insto.service.facade import OsintFacade
from insto.service.history import HistoryStore
from insto.web.app import create_app
from insto.web.security import sign_media_token, verify_media_token
from tests.fakes import FakeBackend

CDN_HOST = "scontent-iad3-1.cdninstagram.com"
JPEG_MAGIC = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" + b"\x00" * 512


def _make_test_client(tmp_path: Path) -> tuple[TestClient, OsintFacade, HistoryStore]:
    cfg = Config(output_dir=tmp_path / "out", db_path=tmp_path / "store.db")
    history = HistoryStore(cfg.db_path)
    backend = FakeBackend()
    backend.profiles["42"] = Profile(
        pk="42",
        username="alice",
        access="public",
        full_name="آلیس",
        biography="تست بیو",
        follower_count=1200,
        following_count=150,
        media_count=5,
        avatar_url=f"https://{CDN_HOST}/avatar.jpg",
    )
    backend.posts["42"] = [
        Post(
            pk="p1",
            code="CODE1",
            taken_at=1714210800,
            media_type="image",
            caption="کپشن تست",
            like_count=50,
            comment_count=3,
            media_urls=[f"https://{CDN_HOST}/p1_orig.jpg"],
            owner_pk="42",
            owner_username="alice",
        )
    ]
    backend.stories["42"] = [
        Story(
            pk="s1",
            taken_at=1714210800,
            expires_at=1714297200,
            media_type="image",
            media_url=f"https://{CDN_HOST}/s1.jpg",
            owner_pk="42",
            owner_username="alice",
        )
    ]
    backend.highlights["42"] = [
        Highlight(
            pk="hl1",
            title="سفر",
            cover_url=f"https://{CDN_HOST}/hl_cover.jpg",
            item_count=1,
            owner_pk="42",
            owner_username="alice",
        )
    ]
    backend.highlight_items["hl1"] = [
        HighlightItem(
            pk="hli1",
            highlight_pk="hl1",
            taken_at=1714210800,
            media_type="image",
            media_url=f"https://{CDN_HOST}/hli1.jpg",
        )
    ]

    def cdn_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "image/jpeg"}, content=JPEG_MAGIC)

    cdn_client = httpx.AsyncClient(
        transport=httpx.MockTransport(cdn_handler),
        follow_redirects=False,
    )
    facade = OsintFacade(backend=backend, history=history, config=cfg, cdn_client=cdn_client)
    app = create_app(
        config=cfg,
        facade=facade,
        web_password="test-secret-password",
        web_secret=b"0123456789abcdef0123456789abcdef",
    )
    return TestClient(app), facade, history


def test_web_auth_rate_limit_and_csrf(tmp_path: Path) -> None:
    client, facade, history = _make_test_client(tmp_path)
    try:
        assert client.get("/healthz").status_code == 200
        assert client.get("/").status_code == 200
        assert client.get("/static/app.css").status_code == 200
        assert client.get("/api/me").status_code == 401
        assert client.get("/api/profile?username=alice").status_code == 401

        for _ in range(5):
            r = client.post("/api/login", json={"password": "wrong"})
            assert r.status_code == 401
        assert client.post("/api/login", json={"password": "wrong"}).status_code == 429

        # Reset rate limiter via different X-Real-IP header for valid login test
        ok = client.post(
            "/api/login",
            json={"password": "test-secret-password"},
            headers={"x-real-ip": "10.0.0.2"},
        )
        assert ok.status_code == 200
        csrf = ok.json()["csrf"]
        assert csrf

        # CSRF check on mutating endpoint
        no_csrf = client.post("/api/watches", json={"username": "alice", "interval_seconds": 300})
        assert no_csrf.status_code == 403

        with_csrf = client.post(
            "/api/watches",
            json={"username": "alice", "interval_seconds": 300},
            headers={"X-CSRF-Token": csrf},
        )
        assert with_csrf.status_code == 200
        assert client.get("/api/watches").json()["items"][0]["user"] == "alice"

        deleted = client.delete("/api/watches/alice", headers={"X-CSRF-Token": csrf})
        assert deleted.status_code == 200
    finally:
        history.close()
        import asyncio

        asyncio.run(facade.aclose())


def test_web_profile_posts_stories_highlights_streaming_and_excel(tmp_path: Path) -> None:
    client, facade, history = _make_test_client(tmp_path)
    try:
        login = client.post("/api/login", json={"password": "test-secret-password"})
        assert login.status_code == 200

        prof = client.get("/api/profile?username=alice").json()
        assert prof["username"] == "alice"
        assert prof["avatar_dl"].startswith("dl/")

        posts = client.get("/api/posts?username=alice&limit=5").json()
        assert len(posts["items"]) == 1
        dl_path = posts["items"][0]["media_items"][0]["dl_url"]

        # Stream original media without writing to server disk
        dl_resp = client.get(f"/{dl_path}?download=1")
        assert dl_resp.status_code == 200
        assert dl_resp.content == JPEG_MAGIC
        assert "attachment" in dl_resp.headers["content-disposition"]
        assert not (tmp_path / "out").exists()

        stories = client.get("/api/stories?username=alice").json()
        assert len(stories["items"]) == 1

        hls = client.get("/api/highlights?username=alice").json()
        assert len(hls["items"]) == 1
        hl_items = client.get("/api/highlights/hl1").json()
        assert len(hl_items["items"]) == 1

        xlsx_resp = client.get("/api/export/posts?username=alice")
        assert xlsx_resp.status_code == 200
        wb = load_workbook(io.BytesIO(xlsx_resp.content))
        assert wb.active is not None
        assert wb.active.views.sheetView[0].rightToLeft is True
    finally:
        history.close()
        import asyncio

        asyncio.run(facade.aclose())


def test_media_token_rejects_non_cdn_and_tampering() -> None:
    secret = b"my-test-secret"
    with pytest.raises(BackendError):
        sign_media_token("https://evil.example.com/x.jpg", filename="x", secret=secret)

    tok = sign_media_token(
        f"https://{CDN_HOST}/ok.jpg",
        filename="ok",
        secret=secret,
        ttl=60,
        now=1000,
    )
    url, name = verify_media_token(tok, secret=secret, now=1010)
    assert url == f"https://{CDN_HOST}/ok.jpg"
    assert name == "ok"

    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exp_exc:
        verify_media_token(tok, secret=secret, now=1100)
    assert exp_exc.value.status_code == 410

    with pytest.raises(HTTPException) as bad_exc:
        verify_media_token(tok + "tamper", secret=secret, now=1010)
    assert bad_exc.value.status_code == 403
    assert time.time() > 0


def test_web_boots_cleanly_when_unconfigured(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("INSTO_HOME", str(tmp_path))
    monkeypatch.delenv("HIKERAPI_TOKEN", raising=False)
    cfg = Config(output_dir=tmp_path / "out", db_path=tmp_path / "store.db", hiker_token=None)
    app = create_app(config=cfg, web_password="pw", web_secret=b"sec" * 8)
    with TestClient(app) as client:
        assert client.get("/healthz").json()["backend_ready"] is False
        client.post("/api/login", json={"password": "pw"})
        assert client.get("/api/status").json()["backend_ready"] is False
        assert client.get("/api/profile?username=alice").status_code == 503
