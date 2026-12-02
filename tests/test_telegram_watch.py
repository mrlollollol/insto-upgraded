"""Tests for Phase 4: Watch rich diffing (new posts/stories), max_watches, and Telegram bot."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from insto.config import Config, load_config
from insto.integrations.telegram import TelegramBotRunner
from insto.models import Post, Profile, Story
from insto.service.facade import OsintFacade
from insto.service.history import HistoryStore
from tests.fakes import FakeBackend

CDN_HOST = "scontent-iad3-1.cdninstagram.com"
JPEG_MAGIC = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" + b"\x00" * 512


async def test_watch_check_rich_detects_new_posts_and_stories(tmp_path: Path) -> None:
    cfg = Config(output_dir=tmp_path / "out", db_path=tmp_path / "store.db")
    history = HistoryStore(cfg.db_path)
    backend = FakeBackend()
    backend.profiles["42"] = Profile(pk="42", username="alice", access="public", biography="v1")
    backend.posts["42"] = [
        Post(pk="p1", code="C1", taken_at=1714210800, media_type="image", owner_username="alice")
    ]
    backend.stories["42"] = [
        Story(
            pk="s1",
            taken_at=1714210800,
            expires_at=1714297200,
            media_type="image",
            media_url=f"https://{CDN_HOST}/s1.jpg",
            owner_username="alice",
        )
    ]
    facade = OsintFacade(backend=backend, history=history, config=cfg)
    try:
        r1 = await facade.watch_check_rich("alice")
        assert r1.diff["first_seen"] is True
        assert r1.new_posts == []
        assert r1.new_stories == []

        backend.profiles["42"] = Profile(pk="42", username="alice", access="public", biography="v2")
        backend.posts["42"].insert(
            0,
            Post(
                pk="p2",
                code="C2",
                taken_at=1714211000,
                media_type="image",
                media_urls=[f"https://{CDN_HOST}/p2.jpg"],
                owner_username="alice",
            ),
        )
        backend.stories["42"].append(
            Story(
                pk="s2",
                taken_at=1714211000,
                expires_at=1714297400,
                media_type="image",
                media_url=f"https://{CDN_HOST}/s2.jpg",
                owner_username="alice",
            )
        )
        r2 = await facade.watch_check_rich("alice")
        assert r2.diff["first_seen"] is False
        assert "biography" in r2.diff["changes"]
        assert [p.pk for p in r2.new_posts] == ["p2"]
        assert [s.pk for s in r2.new_stories] == ["s2"]
    finally:
        await facade.aclose()
        history.close()


def test_configurable_max_watches_overrides_default_3(tmp_path: Path) -> None:
    history = HistoryStore(tmp_path / "store.db")
    try:
        for i in range(5):
            reg = history.register_watch(f"user{i}", 300, max_watches=5)
            assert reg.kind == "created"
        full = history.register_watch("user5", 300, max_watches=5)
        assert full.kind == "full"
    finally:
        history.close()


async def test_telegram_bot_auth_commands_media_excel_and_watch_push(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("INSTO_HOME", str(tmp_path))
    cfg = Config(
        output_dir=tmp_path / "out",
        db_path=tmp_path / "store.db",
        telegram_bot_token="999:TESTTOKEN",
        web_public_url="https://bota.dohnayeri.ir/insto",
    )
    history = HistoryStore(cfg.db_path)
    backend = FakeBackend()
    backend.profiles["42"] = Profile(
        pk="42",
        username="alice",
        access="public",
        full_name="آلیس",
        follower_count=300,
        avatar_url=f"https://{CDN_HOST}/avatar.jpg",
    )
    p1 = Post(
        pk="p1",
        code="CODE1",
        taken_at=1714210800,
        media_type="image",
        caption="پست نمونه",
        media_urls=[f"https://{CDN_HOST}/p1.jpg"],
        owner_pk="42",
        owner_username="alice",
    )
    backend.posts["42"] = [p1]
    backend.posts_by_ref["https://www.instagram.com/p/CODE1/"] = p1
    backend.stories["42"] = [
        Story(
            pk="s1",
            taken_at=1714210800,
            expires_at=1714297200,
            media_type="image",
            media_url=f"https://{CDN_HOST}/s1.jpg",
            owner_username="alice",
        )
    ]

    tg_calls: list[tuple[str, dict[str, Any]]] = []
    tg_raw: list[tuple[str, bytes]] = []

    def tg_handler(request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        tg_raw.append((method, request.content))
        body: dict[str, Any] = {}
        if request.headers.get("content-type", "").startswith("application/json"):
            body = json.loads(request.content.decode("utf-8"))
        tg_calls.append((method, body))
        return httpx.Response(200, json={"ok": True, "result": True})

    def cdn_handler(request: httpx.Request) -> httpx.Response:
        if "oversized.mp4" in str(request.url):
            return httpx.Response(
                200,
                headers={"content-type": "video/mp4", "content-length": str(50 * 1024 * 1024)},
                content=b"",
            )
        return httpx.Response(200, headers={"content-type": "image/jpeg"}, content=JPEG_MAGIC)

    tg_client = httpx.AsyncClient(transport=httpx.MockTransport(tg_handler))
    cdn_client = httpx.AsyncClient(
        transport=httpx.MockTransport(cdn_handler), follow_redirects=False
    )
    facade = OsintFacade(backend=backend, history=history, config=cfg, cdn_client=cdn_client)
    runner = TelegramBotRunner(
        config=cfg,
        facade=facade,
        tg_client=tg_client,
        cdn_client=cdn_client,
        web_secret=b"secret" * 6,
        web_password="my-tg-password",
    )
    try:
        # 1. Unauthorized rejected
        await runner.process_update({"message": {"chat": {"id": 1001}, "text": "@alice"}})
        assert "دسترسی غیرمجاز" in tg_calls[-1][1]["text"]

        # 2. /auth with right password authorizes chat
        await runner.process_update(
            {"message": {"chat": {"id": 1001}, "text": "/auth my-tg-password"}}
        )
        assert runner.auth.is_authorized(1001)
        assert (tmp_path / "telegram_chats.json").is_file()

        # 3. Profile lookup + inline buttons (uncompressed avatar document)
        tg_calls.clear()
        await runner.process_update({"message": {"chat": {"id": 1001}, "text": "@alice"}})
        assert any(m == "sendDocument" for m, _ in tg_calls)
        assert any(m == "sendMessage" and "reply_markup" in b for m, b in tg_calls)

        # 4. Direct post URL download (uncompressed document + direct CDN link)
        tg_calls.clear()
        tg_raw.clear()
        await runner.process_update(
            {
                "message": {
                    "chat": {"id": 1001},
                    "text": "https://www.instagram.com/p/CODE1/",
                }
            }
        )
        assert tg_calls[0][0] == "sendDocument"
        assert b"disable_content_type_detection" in tg_raw[0][1]
        assert b"https://bota.dohnayeri.ir/insto/dl/" in tg_raw[0][1]

        # 4b. Direct story URL download (/stories/<user>/<pk>/)
        tg_calls.clear()
        tg_raw.clear()
        await runner.process_update(
            {
                "message": {
                    "chat": {"id": 1001},
                    "text": "https://www.instagram.com/stories/alice/s1/",
                }
            }
        )
        assert tg_calls[0][0] == "sendDocument"
        assert b"alice_story_s1" in tg_raw[0][1]

        # 5. Oversized >45MB falls back to signed web link
        tg_calls.clear()
        await runner.send_cdn_media(
            1001,
            f"https://{CDN_HOST}/oversized.mp4",
            filename="big_vid",
            caption="ویدئو بزرگ",
        )
        assert tg_calls[0][0] == "sendMessage"
        assert "https://bota.dohnayeri.ir/insto/dl/" in tg_calls[0][1]["text"]

        # 6. /excel sends xlsx document
        tg_calls.clear()
        await runner.process_update({"message": {"chat": {"id": 1001}, "text": "/excel alice"}})
        assert tg_calls[0][0] == "sendDocument"

        # 7. Watch tick pushes new post + new story
        await runner.handle_watch_tick("alice")  # first_seen baseline
        backend.posts["42"].insert(
            0,
            Post(
                pk="p2",
                code="CODE2",
                taken_at=1714212000,
                media_type="image",
                media_urls=[f"https://{CDN_HOST}/p2.jpg"],
                owner_username="alice",
            ),
        )
        tg_calls.clear()
        await runner.handle_watch_tick("alice")
        assert any(m == "sendMessage" and "پست جدید" in b.get("text", "") for m, b in tg_calls)
        assert any(m == "sendDocument" for m, _ in tg_calls)
    finally:
        await runner.aclose()
        await tg_client.aclose()
        await cdn_client.aclose()
        await facade.aclose()
        history.close()


def test_config_telegram_and_watch_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("INSTO_HOME", str(tmp_path))
    monkeypatch.setenv("INSTO_MAX_WATCHES", "15")
    monkeypatch.setenv("INSTO_TELEGRAM_BOT_TOKEN", "12345:SECRETTOKEN")
    monkeypatch.setenv("INSTO_TELEGRAM_ALLOWED_CHAT_IDS", "111, 222")
    cfg = load_config(toml_data={})
    assert cfg.max_watches == 15
    assert cfg.telegram_bot_token == "12345:SECRETTOKEN"
    assert cfg.telegram_allowed_chat_ids == [111, 222]
