from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time
from typing import Any

from fastapi import HTTPException, Request, WebSocket
from sqlalchemy.orm import Session

from app.config import settings as env_settings
from app.models import SystemSetting

SESSION_COOKIE_NAME = "hype_session"
SESSION_TTL_SECONDS = 86400 * 7  # 7 days
DEFAULT_FALLBACK_PASSWORD = "hype123456"

# Simple in-memory login throttle: ip -> (fail_count, lock_until_ts, last_seen_ts)
_LOGIN_FAILS: dict[str, tuple[int, float, float]] = {}


def hash_password(password: str, salt_hex: str | None = None) -> str:
    salt = bytes.fromhex(salt_hex) if salt_hex else secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"{salt.hex()}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        salt_hex, expected_hex = stored_hash.split("$", 1)
        candidate = hash_password(password, salt_hex)
        return hmac.compare_digest(candidate, f"{salt_hex}${expected_hex}")
    except Exception:
        return False


def _get_or_create_secret(db: Session) -> bytes:
    if env_settings.app_secret_key:
        return hashlib.sha256(env_settings.app_secret_key.encode("utf-8")).digest()
    row = db.get(SystemSetting, "auth_secret_hex")
    if row and row.value:
        return bytes.fromhex(row.value)
    raw = secrets.token_bytes(32)
    db.add(SystemSetting(key="auth_secret_hex", value=raw.hex()))
    db.commit()
    return raw


def ensure_default_admin(db: Session) -> None:
    """Ensure an admin account exists in SQLite (bootstrapped from .env or defaults)."""
    _get_or_create_secret(db)
    u_row = db.get(SystemSetting, "auth_username")
    p_row = db.get(SystemSetting, "auth_password_hash")
    if not u_row or not p_row:
        username = (env_settings.admin_username or "admin").strip()
        password = env_settings.admin_password or "hype123456"
        if u_row:
            u_row.value = username
        else:
            db.add(SystemSetting(key="auth_username", value=username))
        hashed = hash_password(password)
        if p_row:
            p_row.value = hashed
        else:
            db.add(SystemSetting(key="auth_password_hash", value=hashed))
        db.commit()


def get_token_version(db: Session) -> str:
    row = db.get(SystemSetting, "auth_token_version")
    if row and row.value:
        return row.value
    db.add(SystemSetting(key="auth_token_version", value="1"))
    db.commit()
    return "1"


def bump_token_version(db: Session) -> str:
    row = db.get(SystemSetting, "auth_token_version")
    try:
        nxt = str(int(row.value) + 1) if (row and row.value) else "2"
    except ValueError:
        nxt = str(int(time.time()))
    if row:
        row.value = nxt
    else:
        db.add(SystemSetting(key="auth_token_version", value=nxt))
    db.commit()
    return nxt


def is_using_default_password(db: Session) -> bool:
    p_row = db.get(SystemSetting, "auth_password_hash")
    if not p_row or not p_row.value:
        return False
    return verify_password(DEFAULT_FALLBACK_PASSWORD, p_row.value)


def create_session_token(db: Session, username: str) -> str:
    secret = _get_or_create_secret(db)
    exp = int(time.time()) + SESSION_TTL_SECONDS
    ver = get_token_version(db)
    payload = f"{username}|{exp}|{ver}"
    sig = hmac.new(secret, payload.encode("utf-8"), hashlib.sha256).hexdigest()
    raw = f"{payload}|{sig}".encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def verify_session_token(db: Session, token: str | None) -> str | None:
    if not token:
        return None
    try:
        decoded = base64.urlsafe_b64decode(token.encode("ascii")).decode("utf-8")
        parts = decoded.rsplit("|", 3)
        if len(parts) != 4:
            return None
        username, exp_str, ver, sig = parts
        exp = int(exp_str)
        if time.time() > exp:
            return None
        secret = _get_or_create_secret(db)
        expected_sig = hmac.new(secret, f"{username}|{exp_str}|{ver}".encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
            return None
        # Ensure token version has not been revoked (password change / logout)
        if ver != get_token_version(db):
            return None
        # Ensure username matches current configured admin
        u_row = db.get(SystemSetting, "auth_username")
        if u_row and u_row.value != username:
            return None
        return username
    except Exception:
        return None


def encrypt_secret(db: Session, plaintext: str) -> str:
    """Authenticated stream encryption (HMAC-SHA256 + SHA256-CTR) using app secret key."""
    if not plaintext:
        return ""
    master = _get_or_create_secret(db)
    enc_key = hashlib.sha256(master + b":enc").digest()
    mac_key = hashlib.sha256(master + b":mac").digest()
    nonce = secrets.token_bytes(16)
    data = plaintext.encode("utf-8")
    out = bytearray(len(data))
    counter = 0
    for i in range(0, len(data), 32):
        block = hashlib.sha256(enc_key + nonce + counter.to_bytes(4, "big")).digest()
        chunk = data[i : i + 32]
        for j, b in enumerate(chunk):
            out[i + j] = b ^ block[j]
        counter += 1
    tag = hmac.new(mac_key, nonce + bytes(out), hashlib.sha256).digest()
    return "enc1:" + base64.urlsafe_b64encode(nonce + tag + bytes(out)).decode("ascii")


def decrypt_secret(db: Session, token: str) -> str:
    if not token:
        return ""
    if not token.startswith("enc1:"):
        return token
    try:
        raw = base64.urlsafe_b64decode(token[5:].encode("ascii"))
        nonce, tag, ct = raw[:16], raw[16:48], raw[48:]
        master = _get_or_create_secret(db)
        enc_key = hashlib.sha256(master + b":enc").digest()
        mac_key = hashlib.sha256(master + b":mac").digest()
        expected_tag = hmac.new(mac_key, nonce + ct, hashlib.sha256).digest()
        if not hmac.compare_digest(tag, expected_tag):
            return ""
        out = bytearray(len(ct))
        counter = 0
        for i in range(0, len(ct), 32):
            block = hashlib.sha256(enc_key + nonce + counter.to_bytes(4, "big")).digest()
            chunk = ct[i : i + 32]
            for j, b in enumerate(chunk):
                out[i + j] = b ^ block[j]
            counter += 1
        return bytes(out).decode("utf-8")
    except Exception:
        return ""


def mask_secret(val: str) -> str:
    s = (val or "").strip()
    if not s:
        return ""
    if len(s) <= 10:
        return "*" * len(s)
    return f"{s[:6]}...{s[-4:]}"


def get_client_ip(request: Request) -> str:
    if env_settings.trust_proxy_headers:
        xff = request.headers.get("x-forwarded-for", "").strip()
        if xff:
            return xff.split(",")[0].strip()
        real_ip = request.headers.get("x-real-ip", "").strip()
        if real_ip:
            return real_ip
    return request.client.host if request.client else "unknown"


def is_https_request(request: Request) -> bool:
    if env_settings.cookie_secure:
        return True
    if request.url.scheme == "https":
        return True
    if request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower() == "https":
        return True
    return False


def _prune_login_fails(now: float) -> None:
    if len(_LOGIN_FAILS) < 200:
        return
    stale = [ip for ip, (_, lock_until, last_seen) in _LOGIN_FAILS.items() if lock_until <= now and now - last_seen > 1800]
    for ip in stale:
        _LOGIN_FAILS.pop(ip, None)


def check_login_throttle(client_ip: str) -> None:
    now = time.time()
    _prune_login_fails(now)
    fails, lock_until, _ = _LOGIN_FAILS.get(client_ip, (0, 0.0, 0.0))
    if lock_until > now:
        wait = int(lock_until - now) + 1
        raise HTTPException(status_code=429, detail=f"登录失败次数过多，请 {wait} 秒后再试")


def record_login_result(client_ip: str, ok: bool) -> None:
    now = time.time()
    if ok:
        _LOGIN_FAILS.pop(client_ip, None)
        return
    fails, _, last_seen = _LOGIN_FAILS.get(client_ip, (0, 0.0, 0.0))
    if last_seen and now - last_seen > 900:
        fails = 0
    fails += 1
    if fails >= 10:
        lock_sec = 300
    elif fails >= 5:
        lock_sec = 60
    else:
        lock_sec = 0
    _LOGIN_FAILS[client_ip] = (fails, now + lock_sec, now)


def get_session_factory_from_app(app: Any):
    return app.state.engine.session_factory


def require_auth(request: Request) -> str:
    if getattr(request.app.state, "auth_disabled", False):
        return "admin"
    token = request.cookies.get(SESSION_COOKIE_NAME)
    sf = get_session_factory_from_app(request.app)
    with sf() as db:
        user = verify_session_token(db, token)
    if not user:
        raise HTTPException(status_code=401, detail="请先登录系统")
    return user


def verify_ws_auth(websocket: WebSocket) -> str | None:
    if getattr(websocket.app.state, "auth_disabled", False):
        return "admin"
    token = websocket.cookies.get(SESSION_COOKIE_NAME)
    sf = get_session_factory_from_app(websocket.app)
    with sf() as db:
        return verify_session_token(db, token)
