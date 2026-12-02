"""Jalali (Solar Hijri) calendar conversion and Persian digit formatting."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal
from zoneinfo import ZoneInfo

CalendarKind = Literal["gregorian", "jalali"]

_TEHRAN_TZ = ZoneInfo("Asia/Tehran")
_PERSIAN_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")

JALALI_MONTHS_FA: tuple[str, ...] = (
    "فروردین",
    "اردیبهشت",
    "خرداد",
    "تیر",
    "مرداد",
    "شهریور",
    "مهر",
    "آبان",
    "آذر",
    "دی",
    "بهمن",
    "اسفند",
)


def to_persian_digits(text: str) -> str:
    """Convert ASCII digits 0-9 in ``text`` to Persian digits ۰-۹."""
    return text.translate(_PERSIAN_DIGITS)


def gregorian_to_jalali(gy: int, gm: int, gd: int) -> tuple[int, int, int]:
    """Convert a Gregorian date (year, month, day) to Jalali (jy, jm, jd)."""
    g_d_m = (0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334)
    gy2 = gy + 1 if gm > 2 else gy
    days = (
        355666
        + (365 * gy)
        + ((gy2 + 3) // 4)
        - ((gy2 + 99) // 100)
        + ((gy2 + 399) // 400)
        + gd
        + g_d_m[gm - 1]
    )
    jy = -1595 + (33 * (days // 12053))
    days %= 12053
    jy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        jy += (days - 1) // 365
        days = (days - 1) % 365
    if days < 186:
        jm = 1 + (days // 31)
        jd = 1 + (days % 31)
    else:
        jm = 7 + ((days - 186) // 30)
        jd = 1 + ((days - 186) % 30)
    return jy, jm, jd


def format_timestamp(
    ts: int | float | None,
    *,
    calendar: CalendarKind = "gregorian",
    fa_digits: bool = False,
    include_time: bool = True,
) -> str:
    """Format a Unix timestamp as Gregorian UTC or Jalali (Asia/Tehran)."""
    if not ts:
        return "—"
    if calendar == "jalali":
        dt = datetime.fromtimestamp(int(ts), tz=_TEHRAN_TZ)
        jy, jm, jd = gregorian_to_jalali(dt.year, dt.month, dt.day)
        out = f"{jy:04d}/{jm:02d}/{jd:02d}"
        if include_time:
            out = f"{out} {dt.hour:02d}:{dt.minute:02d}"
    else:
        dt = datetime.fromtimestamp(int(ts), tz=UTC)
        fmt = "%Y-%m-%d %H:%M" if include_time else "%Y-%m-%d"
        out = dt.strftime(fmt)
    return to_persian_digits(out) if fa_digits else out
