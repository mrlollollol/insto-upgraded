"""DTO renderers — every command lives downstream of these.

Each function takes plain DTOs (or, for `render_profile`, a profile + an
optional `user_about` dict) and returns a `rich` renderable. Commands
choose where to print the result; they never construct rich objects of
their own.

Style names referenced here (`field`, `value`, `accent`, `muted`, …) live
in `insto.ui.theme.INSTO_THEME`. A `Console` without that theme will
silently fall back to plain text — which is what tests want when they
export with `Console.export_text(styles=False)`.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from rich.console import RenderableType
from rich.panel import Panel
from rich.table import Table
from rich.text import Text
from rich.tree import Tree

from insto.i18n import CalendarKind, Lang, format_timestamp, t, to_persian_digits
from insto.models import Highlight, HighlightItem, Post, Profile, User


def _yesno(flag: bool, *, lang: Lang = "en") -> str:
    return t("yes" if flag else "no", lang)


def _fmt_int(n: int, *, lang: Lang = "en") -> str:
    formatted = f"{n:,}".replace(",", " ")
    return to_persian_digits(formatted) if lang == "fa" else formatted


def _fmt_ts(
    ts: int | float | None,
    *,
    calendar: CalendarKind = "gregorian",
    lang: Lang = "en",
) -> str:
    return format_timestamp(ts, calendar=calendar, fa_digits=(lang == "fa"))


def render_profile(
    profile: Profile,
    about: dict[str, Any] | None = None,
    *,
    lang: Lang = "en",
) -> RenderableType:
    """Render a single profile + optional `user_about` payload as a `Panel`.

    The body is a two-column key/value grid; long fields (biography,
    external_url) wrap. The panel title carries the username + access tag.
    """
    body = Table.grid(padding=(0, 2))
    body.add_column(style="field", no_wrap=True)
    body.add_column(style="value", overflow="fold")

    def row(label: str, value: object) -> None:
        body.add_row(label, "" if value in (None, "") else str(value))

    access_label = t(f"access_{profile.access}", lang)
    row(t("pk", lang), profile.pk)
    row(t("full_name", lang), profile.full_name)
    row(t("access", lang), access_label)
    row(t("verified", lang), _yesno(profile.is_verified, lang=lang))
    row(t("private", lang), _yesno(profile.is_private, lang=lang))
    row(t("business", lang), _yesno(profile.is_business, lang=lang))
    row(t("followers", lang), _fmt_int(profile.follower_count, lang=lang))
    row(t("following", lang), _fmt_int(profile.following_count, lang=lang))
    row(t("media", lang), _fmt_int(profile.media_count, lang=lang))
    row(t("biography", lang), profile.biography or "—")
    row(t("external_url", lang), profile.external_url or "—")
    row(t("public_email", lang), profile.public_email or "—")
    row(t("public_phone", lang), profile.public_phone or "—")
    row(t("category", lang), profile.business_category or "—")
    if profile.avatar_url:
        # Modern terminals (iTerm2, kitty, Apple Terminal, recent
        # gnome-terminal) make OSC-8 hyperlinks clickable. Show a short
        # "open" label with the URL embedded so the panel doesn't get
        # disfigured by a 200-char signed CDN URL.
        open_lbl = t("avatar_open_hint", lang)
        propic_lbl = t("avatar_propic_hint", lang)
        avatar_link = Text.from_markup(
            f"[link={profile.avatar_url}]{open_lbl}[/link]  · {propic_lbl}",
        )
        body.add_row(t("avatar", lang), avatar_link)
    else:
        row(t("avatar", lang), "—")
    if profile.previous_usernames:
        row(t("aliases", lang), ", ".join(profile.previous_usernames))
    if about:
        if about.get("country"):
            row(t("country", lang), about["country"])
        if about.get("date"):
            row(t("created", lang), about["date"])
        former = about.get("former_usernames")
        if former and str(former).strip():
            row(t("former_usernames", lang), former)
        for key in ("country_code", "is_eligible_to_show_email"):
            if about.get(key) not in (None, ""):
                row(key.replace("_", " "), about[key])

    title = Text.assemble(
        ("@", "muted"),
        (profile.username, "accent.bold"),
        ("  ", ""),
        (f"[{access_label}]", "muted"),
    )
    return Panel(body, title=title, border_style="panel.border", padding=(1, 2))


def render_user_table(
    users: Sequence[User],
    *,
    title: str | None = None,
    lang: Lang = "en",
) -> Table:
    """Render a list of users as a sortable table (followers / following / likers)."""
    table = Table(
        title=title,
        title_style="section",
        header_style="table.header",
        border_style="panel.border",
        expand=False,
    )
    table.add_column(t("col_index", lang), justify="right", style="muted", no_wrap=True)
    table.add_column(t("col_username", lang), style="accent")
    table.add_column(t("col_full_name", lang), style="value", overflow="fold")
    table.add_column(t("col_private", lang), justify="center", style="muted", no_wrap=True)
    table.add_column(t("col_verified", lang), justify="center", style="muted", no_wrap=True)
    for i, u in enumerate(users, 1):
        idx = to_persian_digits(str(i)) if lang == "fa" else str(i)
        table.add_row(
            idx,
            f"@{u.username}",
            u.full_name or "",
            _yesno(u.is_private, lang=lang),
            _yesno(u.is_verified, lang=lang),
        )
    return table


def render_media_grid(
    posts: Sequence[Post],
    *,
    title: str | None = None,
    lang: Lang = "en",
    calendar: CalendarKind = "gregorian",
) -> Table:
    """Render a list of posts as a grid (`/posts`, `/tagged`, `/captions`)."""
    table = Table(
        title=title,
        title_style="section",
        header_style="table.header",
        border_style="panel.border",
        expand=False,
    )
    table.add_column(t("col_index", lang), justify="right", style="muted", no_wrap=True)
    table.add_column(t("col_code", lang), style="accent", no_wrap=True)
    table.add_column(t("col_type", lang), style="muted", no_wrap=True)
    table.add_column(t("col_taken_at", lang), style="muted", no_wrap=True)
    table.add_column(t("col_likes", lang), justify="right", style="value", no_wrap=True)
    table.add_column(t("col_comments", lang), justify="right", style="value", no_wrap=True)
    table.add_column(t("col_caption", lang), style="value", overflow="ellipsis", max_width=40)
    for i, p in enumerate(posts, 1):
        caption = p.caption.replace("\n", " ").strip()
        idx = to_persian_digits(str(i)) if lang == "fa" else str(i)
        mtype = t(f"media_{p.media_type}", lang) if lang == "fa" else p.media_type
        table.add_row(
            idx,
            p.code,
            mtype,
            _fmt_ts(p.taken_at, calendar=calendar, lang=lang),
            _fmt_int(p.like_count, lang=lang),
            _fmt_int(p.comment_count, lang=lang),
            caption,
        )
    return table


def render_highlights_tree(
    highlights: Sequence[Highlight],
    items_by_highlight: Mapping[str, Sequence[HighlightItem]] | None = None,
    *,
    lang: Lang = "en",
    calendar: CalendarKind = "gregorian",
) -> Tree:
    """Render highlights as a `Tree`."""
    root = Tree(Text(t("highlights", lang), style="section"))
    for h in highlights:
        count_txt = to_persian_digits(str(h.item_count)) if lang == "fa" else str(h.item_count)
        label = Text.assemble(
            (h.title or t("untitled", lang), "accent"),
            (f"  · {t('items_count', lang, count=count_txt)}", "muted"),
        )
        node = root.add(label)
        if items_by_highlight:
            for item in items_by_highlight.get(h.pk, ()):
                mtype = t(f"media_{item.media_type}", lang) if lang == "fa" else item.media_type
                ts_str = _fmt_ts(item.taken_at, calendar=calendar, lang=lang)
                node.add(
                    Text.assemble(
                        (f"{item.pk}", "value"),
                        (f"  · {mtype} · {ts_str}", "muted"),
                    )
                )
    return root


def render_kv(
    rows: Iterable[tuple[str, object]],
    *,
    title: str | None = None,
    key_label: str | None = None,
    value_label: str | None = None,
    lang: Lang = "en",
) -> Table:
    """Render an arbitrary key/value list (top hashtags, mentions, locations)."""
    table = Table(
        title=title,
        title_style="section",
        header_style="table.header",
        border_style="panel.border",
        expand=False,
    )
    k_lbl = key_label if key_label is not None else t("key", lang)
    v_lbl = value_label if value_label is not None else t("count", lang)
    table.add_column(t("col_index", lang), justify="right", style="muted", no_wrap=True)
    table.add_column(k_lbl, style="accent", overflow="fold")
    table.add_column(v_lbl, justify="right", style="value", no_wrap=True)
    for i, (k, v) in enumerate(rows, 1):
        idx = to_persian_digits(str(i)) if lang == "fa" else str(i)
        val = to_persian_digits(str(v)) if lang == "fa" and isinstance(v, int) else str(v)
        table.add_row(idx, str(k), val)
    return table
