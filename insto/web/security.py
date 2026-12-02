"""Authentication, CSRF, rate-limiting, and HMAC-signed CDN stream tokens."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from pathlib import Path

from fastapi import HTTPException, Request, status

from insto.backends._cdn import _validate_url
from insto.config import ensure_config_dir
from insto.exceptions import BackendError

SESSION_COOKIE_NAME = "insto_web_session"
DEFAULT_SESSION_TTL = 12 * 3600
DEFAULT_MEDIA_TOKEN_TTL = 1800
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64u_decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def _read_or_create_secret_file(path: Path, generator: bytes) -> bytes:
    if path.exists():
        data = path.read_bytes().strip()
        if data:
            return data
    ensure_config_dir()
    tmp = path.with_name(path.name + ".part")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(generator)
            fh.flush()
            os.fsync(fh.fileno())
    except Exception:
        if tmp.exists():
            tmp.unlink()
        raise
    os.replace(tmp, path)
    os.chmod(path, 0o600)
    return generator


def ensure_web_secret(home_dir: Path | None = None) -> bytes:
    """Return the HMAC signing secret from env or a 0600 key file."""
    env_val = os.environ.get("INSTO_WEB_SECRET", "").strip()
    if env_val:
        return env_val.encode("utf-8")
    base = home_dir if home_dir is not None else ensure_config_dir()
    return _read_or_create_secret_file(base / "web.secret", secrets.token_hex(32).encode("ascii"))


def resolve_web_password(home_dir: Path | None = None) -> str:
    """Return configured web password or auto-generate one in a 0600 file."""
    env_val = os.environ.get("INSTO_WEB_PASSWORD", "").strip()
    if env_val:
        return env_val
    base = home_dir if home_dir is not None else ensure_config_dir()
    raw = _read_or_create_secret_file(
        base / "web.password",
        secrets.token_urlsafe(16).encode("ascii"),
    )
    return raw.decode("utf-8")


def verify_password(candidate: str, expected: str) -> bool:
    """Verify candidate password using scrypt (if hashed) or constant-time compare."""
    if not candidate or not expected:
        return False
    if expected.startswith("scrypt$"):
        parts = expected.split("$", 2)
        if len(parts) != 3:
            return False
        _, salt_b64, digest_b64 = parts
        try:
            salt = _b64u_decode(salt_b64)
            expected_digest = _b64u_decode(digest_b64)
        except Exception:
            return False
        derived = hashlib.scrypt(
            candidate.encode("utf-8"),
            salt=salt,
            n=16384,
            r=8,
            p=1,
            dklen=len(expected_digest),
        )
        return hmac.compare_digest(derived, expected_digest)
    return hmac.compare_digest(candidate.encode("utf-8"), expected.encode("utf-8"))


def _sign(payload_b64: str, secret: bytes) -> str:
    sig = hmac.new(secret, payload_b64.encode("ascii"), hashlib.sha256).digest()
    return _b64u_encode(sig)


@dataclass(frozen=True, slots=True)
class SessionPayload:
    exp: int
    csrf: str


def issue_session_token(
    secret: bytes,
    *,
    ttl: int = DEFAULT_SESSION_TTL,
    now: int | None = None,
) -> tuple[str, SessionPayload]:
    ts = int(time.time()) if now is None else now
    payload = SessionPayload(exp=ts + ttl, csrf=secrets.token_urlsafe(24))
    raw = json.dumps({"exp": payload.exp, "csrf": payload.csrf}, separators=(",", ":")).encode(
        "utf-8"
    )
    b64 = _b64u_encode(raw)
    return f"{b64}.{_sign(b64, secret)}", payload


def verify_session_token(
    token: str | None,
    secret: bytes,
    *,
    now: int | None = None,
) -> SessionPayload | None:
    if not token or "." not in token:
        return None
    b64, sig = token.split(".", 1)
    expected_sig = _sign(b64, secret)
    if not hmac.compare_digest(sig, expected_sig):
        return None
    try:
        data = json.loads(_b64u_decode(b64).decode("utf-8"))
        exp = int(data["exp"])
        csrf = str(data["csrf"])
    except Exception:
        return None
    ts = int(time.time()) if now is None else now
    if exp < ts or not csrf:
        return None
    return SessionPayload(exp=exp, csrf=csrf)


def sanitize_filename(name: str, *, fallback: str = "media") -> str:
    cleaned = _SAFE_FILENAME_RE.sub("_", name).strip("._")
    return cleaned[:100] or fallback


def sign_media_token(
    url: str,
    *,
    filename: str,
    secret: bytes,
    ttl: int = DEFAULT_MEDIA_TOKEN_TTL,
    now: int | None = None,
) -> str:
    """Create a short-lived HMAC-signed token for streaming a validated IG CDN URL."""
    _validate_url(url)
    ts = int(time.time()) if now is None else now
    body = {
        "u": url,
        "f": sanitize_filename(filename),
        "exp": ts + ttl,
    }
    b64 = _b64u_encode(json.dumps(body, separators=(",", ":")).encode("utf-8"))
    return f"{b64}.{_sign(b64, secret)}"


def verify_media_token(
    token: str,
    *,
    secret: bytes,
    now: int | None = None,
) -> tuple[str, str]:
    """Validate HMAC signature, expiry, and IG CDN host allowlist for ``token``."""
    if not token or "." not in token:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="invalid media token")
    b64, sig = token.split(".", 1)
    if not hmac.compare_digest(sig, _sign(b64, secret)):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="invalid media signature")
    try:
        data = json.loads(_b64u_decode(b64).decode("utf-8"))
        url = str(data["u"])
        filename = sanitize_filename(str(data["f"]))
        exp = int(data["exp"])
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="malformed media token"
        ) from exc
    ts = int(time.time()) if now is None else now
    if exp < ts:
        raise HTTPException(status_code=status.HTTP_410_GONE, detail="media link expired")
    try:
        _validate_url(url)
    except BackendError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    return url, filename


class LoginRateLimiter:
    """Sliding-window IP rate limiter for login attempts."""

    def __init__(self, *, max_attempts: int = 5, window_seconds: int = 300) -> None:
        self._max_attempts = max_attempts
        self._window = window_seconds
        self._attempts: dict[str, deque[float]] = defaultdict(deque)

    def _prune(self, ip: str, now: float) -> deque[float]:
        q = self._attempts[ip]
        cutoff = now - self._window
        while q and q[0] <= cutoff:
            q.popleft()
        return q

    def check(self, ip: str, *, now: float | None = None) -> None:
        ts = time.monotonic() if now is None else now
        q = self._prune(ip, ts)
        if len(q) >= self._max_attempts:
            retry_after = max(1, int(self._window - (ts - q[0])))
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="تعداد تلاش‌های ناموفق بیش از حد مجاز است. لطفاً کمی بعد دوباره امتحان کنید.",
                headers={"Retry-After": str(retry_after)},
            )

    def record_failure(self, ip: str, *, now: float | None = None) -> None:
        ts = time.monotonic() if now is None else now
        q = self._prune(ip, ts)
        q.append(ts)

    def reset(self, ip: str) -> None:
        self._attempts.pop(ip, None)


def client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-real-ip")
    if forwarded:
        return forwarded.strip()
    if request.client and request.client.host:
        return request.client.host
    return "unknown"
