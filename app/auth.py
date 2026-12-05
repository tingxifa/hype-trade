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

# Simple in-memory login throttle: ip -> (fail_count, lock_until_ts)
_LOGIN_FAILS: dict[str, tuple[int, float]] = {}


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


def create_session_token(db: Session, username: str) -> str:
    secret = _get_or_create_secret(db)
    exp = int(time.time()) + SESSION_TTL_SECONDS
    payload = f"{username}|{exp}"
    sig = hmac.new(secret, payload.encode("utf-8"), hashlib.sha256).hexdigest()
    raw = f"{payload}|{sig}".encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def verify_session_token(db: Session, token: str | None) -> str | None:
    if not token:
        return None
    try:
        decoded = base64.urlsafe_b64decode(token.encode("ascii")).decode("utf-8")
        username, exp_str, sig = decoded.rsplit("|", 2)
        exp = int(exp_str)
        if time.time() > exp:
            return None
        secret = _get_or_create_secret(db)
        expected_sig = hmac.new(secret, f"{username}|{exp_str}".encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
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


def check_login_throttle(client_ip: str) -> None:
    fails, lock_until = _LOGIN_FAILS.get(client_ip, (0, 0.0))
    now = time.time()
    if lock_until > now:
        wait = int(lock_until - now) + 1
        raise HTTPException(status_code=429, detail=f"登录失败次数过多，请 {wait} 秒后再试")


def record_login_result(client_ip: str, ok: bool) -> None:
    if ok:
        _LOGIN_FAILS.pop(client_ip, None)
        return
    fails, _ = _LOGIN_FAILS.get(client_ip, (0, 0.0))
    fails += 1
    lock_until = time.time() + (30 if fails >= 5 else 0)
    _LOGIN_FAILS[client_ip] = (fails, lock_until)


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
