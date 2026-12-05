from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from app.auth import (
    SESSION_COOKIE_NAME,
    SESSION_TTL_SECONDS,
    check_login_throttle,
    create_session_token,
    get_session_factory_from_app,
    hash_password,
    record_login_result,
    require_auth,
    verify_password,
    verify_session_token,
)
from app.models import SystemSetting

router = APIRouter(prefix="/api/auth", tags=["auth"])


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=128)


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(..., min_length=1)
    new_username: str | None = Field(None, min_length=2, max_length=64)
    new_password: str = Field(..., min_length=6, max_length=128)


@router.get("/me")
async def auth_me(request: Request):
    if getattr(request.app.state, "auth_disabled", False):
        return {"authenticated": True, "username": "admin"}
    token = request.cookies.get(SESSION_COOKIE_NAME)
    sf = get_session_factory_from_app(request.app)
    with sf() as db:
        user = verify_session_token(db, token)
    return {"authenticated": bool(user), "username": user}


@router.post("/login")
async def auth_login(req: LoginRequest, request: Request, response: Response):
    client_ip = request.client.host if request.client else "unknown"
    check_login_throttle(client_ip)
    sf = get_session_factory_from_app(request.app)
    with sf() as db:
        u_row = db.get(SystemSetting, "auth_username")
        p_row = db.get(SystemSetting, "auth_password_hash")
        stored_user = u_row.value if u_row else "admin"
        stored_hash = p_row.value if p_row else ""
        if req.username.strip() != stored_user or not verify_password(req.password, stored_hash):
            record_login_result(client_ip, False)
            raise HTTPException(status_code=401, detail="用户名或密码错误")
        record_login_result(client_ip, True)
        token = create_session_token(db, stored_user)

    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        max_age=SESSION_TTL_SECONDS,
        path="/",
    )
    return {"ok": True, "username": stored_user}


@router.post("/logout")
async def auth_logout(response: Response):
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return {"ok": True}


@router.post("/change-password")
async def auth_change_password(
    req: ChangePasswordRequest,
    request: Request,
    response: Response,
    current_user: str = Depends(require_auth),
):
    sf = get_session_factory_from_app(request.app)
    with sf() as db:
        u_row = db.get(SystemSetting, "auth_username")
        p_row = db.get(SystemSetting, "auth_password_hash")
        if not p_row or not verify_password(req.current_password, p_row.value):
            raise HTTPException(status_code=400, detail="当前密码不正确")

        new_user = (req.new_username or current_user).strip()
        if u_row:
            u_row.value = new_user
        else:
            db.add(SystemSetting(key="auth_username", value=new_user))
        p_row.value = hash_password(req.new_password)
        db.commit()
        token = create_session_token(db, new_user)

    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        max_age=SESSION_TTL_SECONDS,
        path="/",
    )
    return {"ok": True, "username": new_user, "message": "账号密码已更新"}
