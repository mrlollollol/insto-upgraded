"""Tests for Phase 2: Persian i18n, Jalali calendar, and RTL Excel (.xlsx) export."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from openpyxl import load_workbook
from rich.console import Console

from insto.commands import Session, dispatch
from insto.config import Config, load_config
from insto.i18n import format_timestamp, gregorian_to_jalali, t, to_persian_digits
from insto.models import Highlight, Post, Profile, User
from insto.service.exporter import to_excel
from insto.service.facade import OsintFacade
from insto.service.history import HistoryStore
from insto.ui.render import (
    render_highlights_tree,
    render_media_grid,
    render_profile,
    render_user_table,
)
from insto.ui.theme import INSTO_THEME
from tests.fakes import FakeBackend


def test_jalali_conversion_known_dates() -> None:
    assert gregorian_to_jalali(2024, 4, 27) == (1403, 2, 8)
    assert gregorian_to_jalali(2025, 3, 20) == (1403, 12, 30)
    assert gregorian_to_jalali(2025, 3, 21) == (1404, 1, 1)
    assert gregorian_to_jalali(2026, 12, 2) == (1405, 9, 11)


def test_format_timestamp_jalali_and_persian_digits() -> None:
    # 2024-04-27 12:00:00 UTC == 15:30 Asia/Tehran (+03:30) == 1403/02/08 15:30
    ts = int(datetime(2024, 4, 27, 12, 0, tzinfo=UTC).timestamp())
    assert format_timestamp(ts, calendar="gregorian") == "2024-04-27 12:00"
    assert format_timestamp(ts, calendar="jalali") == "1403/02/08 15:30"
    assert format_timestamp(ts, calendar="jalali", fa_digits=True) == "۱۴۰۳/۰۲/۰۸ ۱۵:۳۰"
    assert format_timestamp(None, calendar="jalali") == "—"
    assert to_persian_digits("42") == "۴۲"


def _new_console() -> Console:
    return Console(theme=INSTO_THEME, record=True, width=120)


def test_render_persian_profile_media_and_highlights() -> None:
    console = _new_console()
    profile = Profile(
        pk="10",
        username="sara_shop",
        access="public",
        full_name="سارا",
        follower_count=1250,
        is_verified=True,
    )
    console.print(render_profile(profile, lang="fa"))
    text = console.export_text(styles=False)
    assert "دنبال‌کننده‌ها" in text
    assert "۱ ۲۵۰" in text
    assert "بله" in text

    post = Post(
        pk="1",
        code="P1",
        taken_at=int(datetime(2024, 4, 27, 12, 0, tzinfo=UTC).timestamp()),
        media_type="image",
        like_count=99,
        comment_count=5,
        caption="تست کپشن",
    )
    c2 = _new_console()
    c2.print(render_media_grid([post], lang="fa", calendar="jalali"))
    grid_text = c2.export_text(styles=False)
    assert "زمان انتشار" in grid_text
    assert "۱۴۰۳/۰۲/۰۸ ۱۵:۳۰" in grid_text
    assert "تصویر" in grid_text

    c3 = _new_console()
    c3.print(
        render_user_table(
            [User(pk="2", username="u2", full_name="کاربر", is_private=True)],
            lang="fa",
        )
    )
    assert "نام کاربری" in c3.export_text(styles=False)

    c4 = _new_console()
    c4.print(render_highlights_tree([Highlight(pk="h1", title="سفر", item_count=3)], lang="fa"))
    assert t("items_count", "fa", count="۳") in c4.export_text(styles=False)


def test_excel_exporter_rtl_jalali_autofilter_and_formula_escape(tmp_path: Path) -> None:
    out_path = tmp_path / "posts.xlsx"
    ts = int(datetime(2024, 4, 27, 12, 0, tzinfo=UTC).timestamp())
    rows = [
        {
            "pk": "101",
            "code": "ABC",
            "taken_at": ts,
            "media_type": "image",
            "like_count": 420,
            "is_verified": True,
            "caption": "=HYPERLINK(\"http://evil\")",
            "media_urls": ["https://cdn.example/1.jpg", "https://cdn.example/2.jpg"],
        }
    ]
    written = to_excel(
        rows,
        command="posts",
        target="@ali",
        dest=out_path,
        lang="fa",
        calendar="jalali",
    )
    assert written == out_path
    assert out_path.is_file()

    wb = load_workbook(out_path)
    ws = wb.active
    assert ws is not None
    assert ws.title == "ali"
    assert ws.views.sheetView[0].rightToLeft is True
    assert ws.freeze_panes == "A2"
    assert ws.auto_filter.ref == "A1:H2"
    assert ws["A1"].value == "شناسه"
    assert ws["C2"].value == "۱۴۰۳/۰۲/۰۸ ۱۵:۳۰"
    assert ws["F2"].value == "بله"
    assert str(ws["G2"].value).startswith("'=HYPERLINK")
    assert ws["H2"].value == "https://cdn.example/1.jpg\nhttps://cdn.example/2.jpg"


def test_excel_exporter_empty_and_non_flat_rejected(tmp_path: Path) -> None:
    empty_path = tmp_path / "empty.xlsx"
    to_excel([], command="followers", target="ali", dest=empty_path, lang="fa")
    wb = load_workbook(empty_path)
    assert wb.active is not None
    assert wb.active["A1"].value == "داده‌ای برای نمایش وجود ندارد"

    with pytest.raises(ValueError, match="not a flat-row command"):
        to_excel([{"a": 1}], command="info", target="ali", dest=tmp_path / "bad.xlsx")


async def test_cli_dispatch_xlsx_and_persian_flags(tmp_path: Path) -> None:
    cfg = Config(output_dir=tmp_path / "out", db_path=tmp_path / "store.db")
    history = HistoryStore(cfg.db_path)
    backend = FakeBackend()
    backend.profiles["42"] = Profile(
        pk="42",
        username="alice",
        access="public",
        full_name="آلیس",
        follower_count=500,
    )
    backend.posts["42"] = [
        Post(
            pk="p1",
            code="C1",
            taken_at=int(datetime(2024, 4, 27, 12, 0, tzinfo=UTC).timestamp()),
            media_type="image",
            caption="سلام دنیا",
            like_count=10,
            owner_pk="42",
            owner_username="alice",
        )
    ]
    facade = OsintFacade(backend=backend, history=history, config=cfg)
    console = _new_console()
    session = Session(target="alice")
    try:
        await dispatch("/info --lang fa", facade=facade, session=session, console=console)
        assert "دنبال‌کننده‌ها" in console.export_text(styles=False)

        xlsx_out = tmp_path / "custom.xlsx"
        await dispatch(
            f"/posts --xlsx {xlsx_out} --lang fa",
            facade=facade,
            session=session,
            console=console,
        )
        assert xlsx_out.is_file()
        wb = load_workbook(xlsx_out)
        assert wb.active is not None
        assert wb.active.views.sheetView[0].rightToLeft is True
    finally:
        await facade.aclose()
        history.close()


def test_config_lang_defaults_jalali_when_persian(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("INSTO_HOME", str(tmp_path))
    monkeypatch.setenv("INSTO_LANG", "fa")
    cfg = load_config(toml_data={})
    assert cfg.lang == "fa"
    assert cfg.calendar == "jalali"
