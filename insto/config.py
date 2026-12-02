"""Config loader: env + ~/.insto/config.toml with cli precedence.

Precedence (highest first): explicit flag (cli_overrides) > env var > toml file >
hard-coded default. The home directory `~/.insto` is created with mode `0700`
and `config.toml` is written with mode `0600`. Loading a world- or
group-readable `config.toml` is refused with a clear `BackendError` so a token
never silently leaks via permissions drift.

Tests can isolate the on-disk state by setting `$INSTO_HOME` to a tmp_path.
"""

from __future__ import annotations

import os
import stat
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import tomli_w

from insto._redact import _PROXY_USERINFO_RE, register_secret
from insto.exceptions import BackendError
from insto.i18n import CalendarKind, Lang, normalize_lang
from insto.ui.theme import DEFAULT_THEME_NAME

CONFIG_HOME_ENV = "INSTO_HOME"
DEFAULT_CONFIG_DIR_NAME = ".insto"

ENV_TOKEN = "HIKERAPI_TOKEN"
ENV_PROXY = "HIKERAPI_PROXY"
ENV_OUTPUT_DIR = "INSTO_OUTPUT_DIR"
ENV_DB_PATH = "INSTO_DB_PATH"
ENV_WATCH_WEBHOOK_URL = "INSTO_WATCH_WEBHOOK_URL"
ENV_THEME = "INSTO_THEME"
ENV_AIOGRAPI_USERNAME = "AIOGRAPI_USERNAME"
ENV_AIOGRAPI_PASSWORD = "AIOGRAPI_PASSWORD"
ENV_AIOGRAPI_TOTP = "AIOGRAPI_TOTP_SEED"
ENV_SKIP_EXISTING = "INSTO_SKIP_EXISTING"
ENV_SAVE_METADATA = "INSTO_SAVE_METADATA"
ENV_DOWNLOAD_CONCURRENCY = "INSTO_DOWNLOAD_CONCURRENCY"
ENV_HQ_UPGRADE = "INSTO_HQ_UPGRADE"
ENV_LANG = "INSTO_LANG"
ENV_CALENDAR = "INSTO_CALENDAR"
ENV_MAX_WATCHES = "INSTO_MAX_WATCHES"
ENV_TELEGRAM_BOT_TOKEN = "INSTO_TELEGRAM_BOT_TOKEN"
ENV_TELEGRAM_CHAT_IDS = "INSTO_TELEGRAM_ALLOWED_CHAT_IDS"
ENV_WEB_PUBLIC_URL = "INSTO_WEB_PUBLIC_URL"
ENV_WEBSESSION_COOKIE = "INSTO_WEBSESSION_COOKIE"
BACKEND_HIKERAPI = "hikerapi"
LEGACY_BACKEND_HIKER = "hiker"
BACKEND_AIOGRAPI = "aiograpi"
BACKEND_WEBSESSION = "websession"
BACKEND_HYBRID = "hybrid"
BACKEND_FAKE = "fake"
HIKERAPI_SECTION = "hikerapi"
LEGACY_HIKER_SECTION = "hiker"

Origin = Literal["flag", "env", "toml", "default"]


def config_dir() -> Path:
    """Return path to ~/.insto (or $INSTO_HOME for test isolation)."""
    override = os.environ.get(CONFIG_HOME_ENV)
    if override:
        return Path(override)
    return Path.home() / DEFAULT_CONFIG_DIR_NAME


def config_file_path() -> Path:
    """Return path to ~/.insto/config.toml."""
    return config_dir() / "config.toml"


def db_path() -> Path:
    """Default sqlite store path (~/.insto/store.db)."""
    return config_dir() / "store.db"


def output_dir() -> Path:
    """Default output directory for exports and downloaded media."""
    return Path("./output")


def cli_history_path() -> Path:
    """Path to the prompt_toolkit history file (~/.insto/cli_history)."""
    return config_dir() / "cli_history"


def ensure_config_dir() -> Path:
    """Create ~/.insto if missing; ensure mode 0700; return its Path."""
    p = config_dir()
    if p.exists():
        if not p.is_dir():
            raise BackendError(f"config dir is not a directory: {p}")
        p.chmod(0o700)
    else:
        p.mkdir(mode=0o700, parents=True, exist_ok=True)
        p.chmod(0o700)
    return p


@dataclass(slots=True)
class Config:
    """Resolved configuration. `sources` maps each key to where its value came from."""

    hiker_token: str | None = None
    hiker_proxy: str | None = None
    output_dir: Path = field(default_factory=lambda: Path("./output"))
    db_path: Path = field(default_factory=db_path)
    cli_history_path: Path = field(default_factory=cli_history_path)
    theme: str = DEFAULT_THEME_NAME
    backend: str = BACKEND_HIKERAPI
    aiograpi_username: str | None = None
    aiograpi_password: str | None = None
    aiograpi_totp_seed: str | None = None
    aiograpi_session_path: Path = field(
        default_factory=lambda: config_dir() / "aiograpi.session.json"
    )
    sources: dict[str, Origin] = field(default_factory=dict)
    watch_webhook_url: str | None = None
    skip_existing: bool = False
    save_metadata: bool = False
    download_concurrency: int = 3
    hq_media_upgrade: bool = False
    lang: Lang = "en"
    calendar: CalendarKind = "gregorian"
    max_watches: int = 10
    telegram_bot_token: str | None = None
    telegram_allowed_chat_ids: list[int] = field(default_factory=list)
    web_public_url: str = "https://bota.dohnayeri.ir/insto"
    websession_cookie: str | None = None


def _as_bool(value: Any, *, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        norm = value.strip().lower()
        if norm in {"1", "true", "yes", "on"}:
            return True
        if norm in {"0", "false", "no", "off"}:
            return False
    return default


def _as_concurrency(value: Any, *, default: int = 3) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, min(10, n))


def _check_not_world_readable(path: Path) -> None:
    """Raise BackendError if `path` has any group/other permission bits set."""
    st = path.stat()
    leaked = st.st_mode & (stat.S_IRWXG | stat.S_IRWXO)
    if leaked:
        raise BackendError(
            f"refusing to read group/world-accessible config: {path} "
            f"(mode={oct(st.st_mode & 0o777)}); chmod 600 required"
        )


def _read_toml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    _check_not_world_readable(path)
    with path.open("rb") as f:
        return tomllib.load(f)


def _pick(
    cli: dict[str, Any],
    cli_key: str,
    env_var: str | None,
    toml_value: Any,
    default: Any,
) -> tuple[Any, Origin]:
    """Apply precedence: cli > env > toml > default."""
    if cli_key in cli and cli[cli_key] is not None:
        return cli[cli_key], "flag"
    if env_var:
        env_value = os.environ.get(env_var)
        if env_value is not None and env_value != "":
            return env_value, "env"
    if toml_value is not None:
        return toml_value, "toml"
    return default, "default"


def normalize_backend(value: Any) -> str:
    """Return the public backend name, accepting legacy config aliases."""
    backend = str(value) if value else BACKEND_HIKERAPI
    if backend == LEGACY_BACKEND_HIKER:
        return BACKEND_HIKERAPI
    return backend


def load_config(
    cli_overrides: dict[str, Any] | None = None,
    *,
    toml_data: dict[str, Any] | None = None,
) -> Config:
    """Build a Config with precedence: cli_overrides > env > toml > defaults.

    Recognised `cli_overrides` keys:
        hiker_token, hiker_proxy, output_dir, db_path
    """
    cli = cli_overrides or {}
    toml_data = _read_toml(config_file_path()) if toml_data is None else toml_data
    raw_hikerapi = toml_data.get(HIKERAPI_SECTION)
    raw_legacy_hiker = toml_data.get(LEGACY_HIKER_SECTION)
    if isinstance(raw_hikerapi, dict):
        hiker_toml: dict[str, Any] = raw_hikerapi
    elif isinstance(raw_legacy_hiker, dict):
        hiker_toml = raw_legacy_hiker
    else:
        hiker_toml = {}
    raw_aio = toml_data.get("aiograpi")
    aio_toml: dict[str, Any] = raw_aio if isinstance(raw_aio, dict) else {}
    raw_dl = toml_data.get("downloads")
    dl_toml: dict[str, Any] = raw_dl if isinstance(raw_dl, dict) else {}
    raw_watch = toml_data.get("watch")
    watch_toml: dict[str, Any] = raw_watch if isinstance(raw_watch, dict) else {}
    raw_tg = toml_data.get("telegram")
    tg_toml: dict[str, Any] = raw_tg if isinstance(raw_tg, dict) else {}
    raw_web = toml_data.get("web")
    web_toml: dict[str, Any] = raw_web if isinstance(raw_web, dict) else {}
    raw_ws = toml_data.get("websession")
    ws_toml: dict[str, Any] = raw_ws if isinstance(raw_ws, dict) else {}

    sources: dict[str, Origin] = {}

    token, sources["hikerapi.token"] = _pick(
        cli, "hiker_token", ENV_TOKEN, hiker_toml.get("token"), None
    )
    proxy, sources["hikerapi.proxy"] = _pick(
        cli, "hiker_proxy", ENV_PROXY, hiker_toml.get("proxy"), None
    )
    out_value, sources["output_dir"] = _pick(
        cli, "output_dir", ENV_OUTPUT_DIR, toml_data.get("output_dir"), "./output"
    )
    db_value, sources["db_path"] = _pick(
        cli, "db_path", ENV_DB_PATH, toml_data.get("db_path"), str(db_path())
    )
    theme_value, sources["theme"] = _pick(
        cli, "theme", ENV_THEME, toml_data.get("theme"), DEFAULT_THEME_NAME
    )
    backend_value, sources["backend"] = _pick(
        cli, "backend", "INSTO_BACKEND", toml_data.get("backend"), BACKEND_HIKERAPI
    )
    aio_user, sources["aiograpi.username"] = _pick(
        cli, "aiograpi_username", ENV_AIOGRAPI_USERNAME, aio_toml.get("username"), None
    )
    aio_pass, sources["aiograpi.password"] = _pick(
        cli, "aiograpi_password", ENV_AIOGRAPI_PASSWORD, aio_toml.get("password"), None
    )
    aio_totp, sources["aiograpi.totp_seed"] = _pick(
        cli, "aiograpi_totp_seed", ENV_AIOGRAPI_TOTP, aio_toml.get("totp_seed"), None
    )
    aio_session_raw = aio_toml.get("session_path")
    aio_session = (
        Path(str(aio_session_raw)).expanduser().resolve()
        if aio_session_raw
        else config_dir() / "aiograpi.session.json"
    )
    sources["aiograpi.session_path"] = "toml" if aio_session_raw else "default"
    sources["cli_history_path"] = "default"
    watch_webhook_url = os.environ.get(ENV_WATCH_WEBHOOK_URL) or None
    sources["watch.webhook_url"] = "env" if watch_webhook_url else "default"

    skip_raw, sources["downloads.skip_existing"] = _pick(
        cli, "skip_existing", ENV_SKIP_EXISTING, dl_toml.get("skip_existing"), False
    )
    meta_raw, sources["downloads.save_metadata"] = _pick(
        cli, "save_metadata", ENV_SAVE_METADATA, dl_toml.get("save_metadata"), False
    )
    conc_raw, sources["downloads.concurrency"] = _pick(
        cli, "download_concurrency", ENV_DOWNLOAD_CONCURRENCY, dl_toml.get("concurrency"), 3
    )
    hq_raw, sources["downloads.hq_upgrade"] = _pick(
        cli, "hq_media_upgrade", ENV_HQ_UPGRADE, dl_toml.get("hq_upgrade"), False
    )
    lang_raw, sources["lang"] = _pick(
        cli, "lang", ENV_LANG, toml_data.get("lang"), "en"
    )
    resolved_lang = normalize_lang(lang_raw, default="en")
    default_cal: CalendarKind = "jalali" if resolved_lang == "fa" else "gregorian"
    cal_raw, sources["calendar"] = _pick(
        cli, "calendar", ENV_CALENDAR, toml_data.get("calendar"), default_cal
    )
    resolved_cal: CalendarKind = (
        "jalali" if str(cal_raw).strip().lower() == "jalali" else "gregorian"
    )
    max_w_raw, sources["watch.max_watches"] = _pick(
        cli, "max_watches", ENV_MAX_WATCHES, watch_toml.get("max_watches"), 10
    )
    try:
        max_watches = max(1, min(50, int(max_w_raw)))
    except (TypeError, ValueError):
        max_watches = 10

    tg_token, sources["telegram.bot_token"] = _pick(
        cli, "telegram_bot_token", ENV_TELEGRAM_BOT_TOKEN, tg_toml.get("bot_token"), None
    )
    tg_chats_raw, sources["telegram.allowed_chat_ids"] = _pick(
        cli,
        "telegram_allowed_chat_ids",
        ENV_TELEGRAM_CHAT_IDS,
        tg_toml.get("allowed_chat_ids"),
        [],
    )
    tg_chat_ids: list[int] = []
    if isinstance(tg_chats_raw, str):
        for part in tg_chats_raw.split(","):
            s = part.strip()
            if s.lstrip("-").isdigit():
                tg_chat_ids.append(int(s))
    elif isinstance(tg_chats_raw, list):
        for item in tg_chats_raw:
            try:
                tg_chat_ids.append(int(item))
            except (TypeError, ValueError):
                continue

    web_pub_raw, sources["web.public_url"] = _pick(
        cli,
        "web_public_url",
        ENV_WEB_PUBLIC_URL,
        web_toml.get("public_url"),
        "https://bota.dohnayeri.ir/insto",
    )
    ws_cookie, sources["websession.cookie"] = _pick(
        cli, "websession_cookie", ENV_WEBSESSION_COOKIE, ws_toml.get("cookie"), None
    )

    # Register the resolved token / proxy with the redaction set so any error
    # message that happens to echo them (SDK exception strings, httpx logs,
    # tracebacks containing constructor args) is scrubbed before reaching
    # stderr or the rotating log file. `register_secret` is a no-op for
    # values shorter than 4 chars, so empty/short fixtures are safe.
    if isinstance(token, str):
        register_secret(token)
    if isinstance(proxy, str):
        register_secret(proxy)
    if isinstance(aio_pass, str):
        register_secret(aio_pass)
    if isinstance(aio_totp, str):
        register_secret(aio_totp)
    if watch_webhook_url:
        register_secret(watch_webhook_url)
    if isinstance(tg_token, str):
        register_secret(tg_token)
    if isinstance(ws_cookie, str):
        register_secret(ws_cookie)

    return Config(
        hiker_token=token,
        hiker_proxy=proxy,
        output_dir=Path(out_value),
        db_path=Path(db_value),
        cli_history_path=cli_history_path(),
        watch_webhook_url=watch_webhook_url,
        theme=str(theme_value) if theme_value else DEFAULT_THEME_NAME,
        backend=normalize_backend(backend_value),
        aiograpi_username=aio_user,
        aiograpi_password=aio_pass,
        aiograpi_totp_seed=aio_totp,
        aiograpi_session_path=aio_session,
        sources=sources,
        skip_existing=_as_bool(skip_raw, default=False),
        save_metadata=_as_bool(meta_raw, default=False),
        download_concurrency=_as_concurrency(conc_raw, default=3),
        hq_media_upgrade=_as_bool(hq_raw, default=False),
        lang=resolved_lang,
        calendar=resolved_cal,
        max_watches=max_watches,
        telegram_bot_token=tg_token,
        telegram_allowed_chat_ids=tg_chat_ids,
        web_public_url=str(web_pub_raw).rstrip("/"),
        websession_cookie=ws_cookie,
    )


def write_config(values: dict[str, Any]) -> Path:
    """Write `values` to ~/.insto/config.toml as 0600. Refuse world-readable result.

    `values` mirrors what `load_config` reads, e.g.
    `{"hikerapi": {"token": "...", "proxy": "..."}, "output_dir": "./out"}`.
    """
    ensure_config_dir()
    path = config_file_path()
    payload = tomli_w.dumps(values).encode("utf-8")
    tmp = path.parent / f"{path.name}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
    except Exception:
        if tmp.exists():
            tmp.unlink()
        raise
    os.replace(tmp, path)
    path.chmod(0o600)
    leaked = path.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO)
    if leaked:
        path.unlink()
        raise BackendError(
            f"refusing to leave group/world-accessible config: {path} "
            f"(mode={oct(path.stat().st_mode & 0o777)})"
        )
    return path


def _redact(value: str) -> str:
    """Mask all but the last 4 chars of a secret."""
    if len(value) <= 4:
        return "***"
    return f"***{value[-4:]}"


def effective_config_report(config: Config) -> list[dict[str, Any]]:
    """Return rows of `{key, value, origin}` for the `/config` command."""
    redacted_keys = {
        "hikerapi.token",
        "aiograpi.password",
        "aiograpi.totp_seed",
        "telegram.bot_token",
        "websession.cookie",
    }
    snapshot: dict[str, Any] = {
        "hikerapi.token": config.hiker_token,
        "hikerapi.proxy": config.hiker_proxy,
        "output_dir": str(config.output_dir),
        "db_path": str(config.db_path),
        "cli_history_path": str(config.cli_history_path),
        "watch.webhook_url": "configured" if config.watch_webhook_url else "disabled",
        "theme": config.theme,
        "backend": config.backend,
        "aiograpi.username": config.aiograpi_username,
        "aiograpi.password": config.aiograpi_password,
        "aiograpi.totp_seed": config.aiograpi_totp_seed,
        "aiograpi.session_path": str(config.aiograpi_session_path),
        "downloads.skip_existing": config.skip_existing,
        "downloads.save_metadata": config.save_metadata,
        "downloads.concurrency": config.download_concurrency,
        "downloads.hq_upgrade": config.hq_media_upgrade,
        "lang": config.lang,
        "calendar": config.calendar,
        "watch.max_watches": config.max_watches,
        "telegram.bot_token": config.telegram_bot_token,
        "websession.cookie": config.websession_cookie,
    }
    rows: list[dict[str, Any]] = []
    for key, value in snapshot.items():
        display: Any
        if value is None:
            display = None
        elif key in redacted_keys:
            display = _redact(str(value))
        elif key == "hikerapi.proxy":
            # Proxy URLs may carry `user:pass@host:port` userinfo. Mask the
            # credentials but keep the host/port visible so the operator can
            # still verify which proxy is configured.
            display = _PROXY_USERINFO_RE.sub(r"\1***:***@", str(value))
        else:
            display = value
        rows.append(
            {
                "key": key,
                "value": display,
                "origin": config.sources.get(key, "default"),
            }
        )
    return rows
