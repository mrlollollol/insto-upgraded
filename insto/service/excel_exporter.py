"""Professional RTL-capable Excel (.xlsx) exporter for flat command outputs."""

from __future__ import annotations

import io
import os
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import IO, Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from insto.i18n import CalendarKind, Lang, format_timestamp

_HEADER_LABELS_FA: dict[str, str] = {
    "pk": "شناسه",
    "username": "نام کاربری",
    "full_name": "نام کامل",
    "is_private": "خصوصی",
    "is_verified": "تیک آبی",
    "code": "کد پست",
    "taken_at": "زمان انتشار",
    "created_at": "زمان ثبت",
    "expires_at": "زمان انقضا",
    "media_type": "نوع رسانه",
    "owner_username": "مالک پیج",
    "user_username": "نام کاربری",
    "like_count": "تعداد لایک",
    "comment_count": "تعداد کامنت",
    "caption": "کپشن",
    "text": "متن",
    "location_name": "موقعیت مکانی",
    "hashtags": "هشتگ‌ها",
    "mentions": "منشن‌ها",
    "media_urls": "لینک‌های اصلی مدیا",
    "count": "تعداد",
    "score": "امتیاز",
    "likes": "لایک‌ها",
    "comments": "کامنت‌ها",
    "name": "نام",
    "collection_type": "نوع مجموعه",
    "media_count": "تعداد مدیا",
    "reply_to_pk": "پاسخ به",
    "media_pk": "شناسه پست",
    "user_pk": "شناسه کاربر",
    "address": "آدرس",
    "city": "شهر",
    "lat": "عرض جغرافیایی",
    "lng": "طول جغرافیایی",
}

_TIMESTAMP_FIELDS: frozenset[str] = frozenset({"taken_at", "created_at", "expires_at"})
_WRAP_FIELDS: frozenset[str] = frozenset({"caption", "text", "biography", "media_urls", "address"})
_CENTER_FIELDS: frozenset[str] = frozenset(
    {"is_private", "is_verified", "media_type", "code", "taken_at", "created_at", "expires_at"}
)
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _escape_formula(value: str) -> str:
    if value.startswith(_FORMULA_PREFIXES):
        return "'" + value
    return value


def _cell_value(
    key: str,
    value: Any,
    *,
    lang: Lang,
    calendar: CalendarKind,
) -> Any:
    if value is None:
        return ""
    if isinstance(value, bool):
        if lang == "fa":
            return "بله" if value else "خیر"
        return "yes" if value else "no"
    if key in _TIMESTAMP_FIELDS and isinstance(value, (int, float)) and value > 0:
        return format_timestamp(value, calendar=calendar, fa_digits=(lang == "fa"))
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, (list, tuple)):
        sep = "\n" if key == "media_urls" else "، " if lang == "fa" else ", "
        return _escape_formula(sep.join(str(v) for v in value))
    return _escape_formula(str(value))


def _header_title(key: str, *, lang: Lang) -> str:
    if lang == "fa":
        return _HEADER_LABELS_FA.get(key, key)
    return key


def to_xlsx(
    rows: Iterable[Mapping[str, Any]],
    *,
    command: str,
    target: str | None = None,
    dest: Path | IO[bytes],
    lang: Lang = "fa",
    calendar: CalendarKind = "jalali",
) -> Path | None:
    """Export flat rows as a styled RTL/LTR Excel (.xlsx) workbook."""
    rows_list = list(rows)
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    sheet_title = (target or command or "data").lstrip("@")[:31] or "data"
    ws.title = "".join("_" if ch in r'[]:*?/\\' else ch for ch in sheet_title)

    is_rtl = lang == "fa"
    ws.views.sheetView[0].rightToLeft = is_rtl

    if not rows_list:
        ws["A1"] = "داده‌ای برای نمایش وجود ندارد" if is_rtl else "No rows"
        return _save_workbook(wb, dest)

    headers: list[str] = []
    seen: set[str] = set()
    for row in rows_list:
        for key in row:
            if key not in seen:
                headers.append(key)
                seen.add(key)

    font_name = "Tahoma"
    header_font = Font(name=font_name, size=10, bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="1E293B", end_color="1E293B", fill_type="solid")
    zebra_fill = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")
    body_font = Font(name=font_name, size=10, color="0F172A")
    thin = Side(border_style="thin", color="E2E8F0")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    header_align = Alignment(horizontal="center", vertical="center", wrap_text=True)
    ws.row_dimensions[1].height = 26
    col_widths: list[int] = []
    for col_idx, key in enumerate(headers, start=1):
        title = _header_title(key, lang=lang)
        cell = ws.cell(row=1, column=col_idx, value=title)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = header_align
        cell.border = border
        col_widths.append(len(title) + 4)

    default_horiz = "right" if is_rtl else "left"
    for row_idx, raw_row in enumerate(rows_list, start=2):
        is_even = row_idx % 2 == 0
        for col_idx, key in enumerate(headers, start=1):
            val = _cell_value(key, raw_row.get(key), lang=lang, calendar=calendar)
            cell = ws.cell(row=row_idx, column=col_idx, value=val)
            cell.font = body_font
            cell.border = border
            if is_even:
                cell.fill = zebra_fill
            horiz = "center" if key in _CENTER_FIELDS else default_horiz
            cell.alignment = Alignment(
                horizontal=horiz,
                vertical="center",
                wrap_text=key in _WRAP_FIELDS,
            )
            text_len = max((len(line) for line in str(val).splitlines()), default=0)
            col_widths[col_idx - 1] = max(col_widths[col_idx - 1], min(text_len + 3, 48))

    for col_idx, width in enumerate(col_widths, start=1):
        ws.column_dimensions[get_column_letter(col_idx)].width = max(10, min(width, 48))

    last_col = get_column_letter(len(headers))
    last_row = len(rows_list) + 1
    ws.auto_filter.ref = f"A1:{last_col}{last_row}"
    ws.freeze_panes = "A2"
    return _save_workbook(wb, dest)


def _save_workbook(wb: Workbook, dest: Path | IO[bytes]) -> Path | None:
    if isinstance(dest, Path):
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        wb.save(tmp)
        os.replace(tmp, dest)
        return dest
    buf = io.BytesIO()
    wb.save(buf)
    dest.write(buf.getvalue())
    return None
