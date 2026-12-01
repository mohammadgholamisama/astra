from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.security import OAuth2PasswordRequestForm
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import authenticate_admin, get_current_admin, oauth2_scheme
from app.core.database import get_db
from app.core.security import create_access_token, hash_password, verify_password
from app.models.admin import Admin
from app.schemas.auth import AdminOut, Token
from app.services.login_protect import (
    LoginBlock,
    check_login_allowed,
    client_ip_from_request,
    register_login_failure,
    register_login_success,
)

router = APIRouter(tags=["Admin"])

# Uniform timing when username is missing / inactive (anti user-enum + timing).
_DUMMY_HASH = hash_password("astra-login-timing-pad")


class ChangePasswordIn(BaseModel):
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=8, max_length=128)


class ChangePasswordOut(BaseModel):
    ok: bool = True
    message: str = "رمز عبور تغییر کرد"


def _raise_login_block(block: LoginBlock) -> None:
    raise HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail={
            "code": "LOGIN_LOCKED",
            "message": block.message,
            "retry_after": int(block.retry_after),
        },
        headers={"Retry-After": str(max(1, int(block.retry_after)))},
    )


async def _session_admin(
    request: Request,
    token: str | None = Depends(oauth2_scheme),
    db: AsyncSession = Depends(get_db),
) -> Admin:
    """Password change: JWT panel session only (block API keys)."""
    if request.headers.get("X-Api-Key"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "SESSION_REQUIRED", "message": "فقط با ورود به پنل"},
        )
    auth = request.headers.get("Authorization") or ""
    if auth.lower().startswith("apikey "):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "SESSION_REQUIRED", "message": "فقط با ورود به پنل"},
        )
    bearer = token
    if not bearer and auth.lower().startswith("bearer "):
        bearer = auth[7:].strip()
    if not bearer:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")

    from app.core.security import decode_token

    payload = decode_token(bearer)
    if not payload or "sub" not in payload:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")

    result = await db.execute(select(Admin).where(Admin.username == payload["sub"]))
    admin = result.scalar_one_or_none()
    if not admin or not admin.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Admin not found")
    return admin


@router.post("/api/admin/token", response_model=Token)
async def login_token(
    request: Request,
    response: Response,
    form_data: OAuth2PasswordRequestForm = Depends(),
    db: AsyncSession = Depends(get_db),
):
    """Admin password login with IP/username brute-force lockout."""
    ip = client_ip_from_request(request)
    username = (form_data.username or "").strip()

    blocked = check_login_allowed(ip, username)
    if blocked:
        _raise_login_block(blocked)

    admin = await authenticate_admin(db, username, form_data.password)
    if not admin:
        # Equalize timing when user missing / inactive
        try:
            verify_password(form_data.password or "", _DUMMY_HASH)
        except Exception:  # noqa: BLE001
            pass
        new_block = register_login_failure(ip, username)
        # Same generic message — never reveal whether the username exists
        if new_block:
            _raise_login_block(new_block)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "code": "BAD_CREDENTIALS",
                "message": "نام کاربری یا رمز عبور اشتباه است",
            },
        )

    register_login_success(ip, username)
    token = create_access_token(admin.username)
    response.headers["Cache-Control"] = "no-store"
    return Token(access_token=token)


@router.get("/api/admin", response_model=AdminOut)
async def get_admin(admin=Depends(get_current_admin)):
    return AdminOut(username=admin.username, is_sudo=admin.is_sudo)


@router.post("/api/admin/change-password", response_model=ChangePasswordOut)
async def change_password(
    body: ChangePasswordIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(_session_admin),
):
    ip = client_ip_from_request(request)
    # Reuse login lock keys scoped by admin username for wrong current password
    guard_user = f"pwchange:{admin.username}"
    blocked = check_login_allowed(ip, guard_user)
    if blocked:
        _raise_login_block(blocked)

    if not verify_password(body.current_password, admin.hashed_password):
        new_block = register_login_failure(ip, guard_user)
        if new_block:
            _raise_login_block(new_block)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "BAD_PASSWORD", "message": "رمز فعلی اشتباه است"},
        )
    register_login_success(ip, guard_user)
    new_pw = (body.new_password or "").strip()
    if len(new_pw) < 8:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "WEAK_PASSWORD", "message": "رمز جدید حداقل ۸ کاراکتر باشد"},
        )
    if new_pw == body.current_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "SAME_PASSWORD",
                "message": "رمز جدید باید با رمز فعلی فرق داشته باشد",
            },
        )
    admin.hashed_password = hash_password(new_pw)
    await db.commit()
    return ChangePasswordOut(message="رمز عبور با موفقیت تغییر کرد")
