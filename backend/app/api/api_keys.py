"""Admin API keys — JWT panel only for manage; X-Api-Key hard-denied here."""

from __future__ import annotations

import secrets
from hashlib import sha256

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_admin
from app.core.database import get_db
from app.models.admin import Admin
from app.models.api_key import ApiKey
from app.schemas.api_key import (
    ApiKeyCreate,
    ApiKeyCreated,
    ApiKeyOut,
    ApiKeyScopeCatalog,
    ApiKeyScopeOption,
    ApiKeyUpdate,
)
from app.services import docs_access as docs_svc

router = APIRouter(tags=["API Keys"])


def _require_jwt_admin(request: Request) -> None:
    """Block X-Api-Key from managing keys even if scopes were misconfigured."""
    if request.headers.get("X-Api-Key"):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "API_KEY_ROUTE_DENIED",
                "message": "مدیریت کلیدهای API فقط با ورود پنل مجاز است",
            },
        )
    auth = (request.headers.get("Authorization") or "").strip()
    if auth.lower().startswith("apikey "):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "API_KEY_ROUTE_DENIED",
                "message": "مدیریت کلیدهای API فقط با ورود پنل مجاز است",
            },
        )
    # Bearer pg_key_… also counts as API key auth in deps — reject here too.
    if auth.lower().startswith("bearer "):
        maybe = auth[7:].strip()
        if maybe.startswith("pg_key_"):
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "API_KEY_ROUTE_DENIED",
                    "message": "مدیریت کلیدهای API فقط با ورود پنل مجاز است",
                },
            )


def _to_out(record: ApiKey, docs_enabled: list[str]) -> ApiKeyOut:
    raw = getattr(record, "allowed_routes", None)
    if raw is not None and not isinstance(raw, list):
        raw = None
    mode = docs_svc.scope_mode_for(raw)
    effective = docs_svc.effective_routes_for_key(raw, docs_enabled)
    if raw is None:
        routes_out = None
    else:
        routes_out = effective
        if not effective:
            mode = "empty"
        else:
            mode = docs_svc.scope_mode_for(effective)
    return ApiKeyOut(
        id=record.id,
        name=record.name,
        key_prefix=record.key_prefix,
        note=record.note,
        is_active=record.is_active,
        expires_at=record.expires_at,
        created_at=record.created_at,
        allowed_routes=routes_out,
        scope_count=len(effective),
        scope_mode=mode,
    )


@router.get("/api/admin/api-keys/scope-catalog", response_model=ApiKeyScopeCatalog)
async def api_key_scope_catalog(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _admin: Admin = Depends(get_current_admin),
):
    _require_jwt_admin(request)
    enabled = set(await docs_svc.load_routes(db))
    # Always show the curated eligible list (clear Persian titles) — never dump
    # every FastAPI route. docs_enabled marks whether runtime ceiling currently includes it.
    routes = [
        ApiKeyScopeOption(
            key=str(row["key"]),
            method=str(row["method"]),
            path=str(row["path"]),
            summary=str(row.get("summary") or row["key"]),
            explain=str(row.get("explain") or ""),
            category=str(row.get("category") or "سایر"),
            risk=str(row.get("risk") or "read"),
            default=bool(row.get("default")),
            docs_enabled=bool(row.get("docs_enabled")),
        )
        for row in docs_svc.api_key_scope_catalog_rows(docs_enabled=enabled)
    ]
    return ApiKeyScopeCatalog(
        routes=routes,
        defaults=list(docs_svc.DEFAULT_ROUTES),
        docs_enabled_keys=sorted(enabled),
    )


@router.post("/api/admin/api-keys", response_model=ApiKeyCreated)
async def create_api_key(
    body: ApiKeyCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    _require_jwt_admin(request)
    docs_enabled = await docs_svc.load_routes(db)
    # New keys default to shop/bot safe set (never inherit full docs by accident).
    requested = (
        list(docs_svc.DEFAULT_ROUTES)
        if body.allowed_routes is None
        else list(body.allowed_routes)
    )
    # Ensure selected eligible routes are also in docs ceiling so the key works.
    docs_enabled = await docs_svc.ensure_docs_includes_routes(db, requested)
    scopes = docs_svc.sanitize_key_allowed_routes(
        requested,
        docs_enabled=docs_enabled,
        default_if_none=False,
    )
    raw = f"pg_key_{secrets.token_urlsafe(32)}"
    record = ApiKey(
        name=body.name.strip(),
        note=(body.note or None),
        expires_at=body.expires_at,
        key_hash=sha256(raw.encode()).hexdigest(),
        key_prefix=raw[:12],
        admin_id=admin.id,
        allowed_routes=scopes,
    )
    db.add(record)
    await db.commit()
    await db.refresh(record)
    out = _to_out(record, docs_enabled)
    return ApiKeyCreated(**out.model_dump(), key=raw)


@router.get("/api/admin/api-keys", response_model=list[ApiKeyOut])
async def list_api_keys(
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    _require_jwt_admin(request)
    docs_enabled = await docs_svc.load_routes(db)
    result = await db.execute(
        select(ApiKey).where(ApiKey.admin_id == admin.id).order_by(ApiKey.id.desc())
    )
    return [_to_out(k, docs_enabled) for k in result.scalars().all()]


@router.put("/api/admin/api-keys/{key_id}", response_model=ApiKeyOut)
async def update_api_key(
    key_id: int,
    body: ApiKeyUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    _require_jwt_admin(request)
    result = await db.execute(
        select(ApiKey).where(ApiKey.id == key_id, ApiKey.admin_id == admin.id)
    )
    record = result.scalar_one_or_none()
    if not record:
        raise HTTPException(status_code=404, detail="API key not found")
    docs_enabled = await docs_svc.load_routes(db)
    if body.name is not None:
        record.name = body.name.strip()
    if body.note is not None:
        record.note = body.note.strip() or None
    if body.is_active is not None:
        record.is_active = bool(body.is_active)
    if body.expires_at is not None:
        record.expires_at = body.expires_at
    if "allowed_routes" in body.model_fields_set:
        # Explicit empty list allowed (deny all). None in update means «don't touch»
        # — but Field default None with model_fields_set distinguishes omit vs null.
        if body.allowed_routes is None:
            # Client sent null → legacy inherit curated∩docs
            record.allowed_routes = None
        else:
            docs_enabled = await docs_svc.ensure_docs_includes_routes(
                db, list(body.allowed_routes)
            )
            record.allowed_routes = docs_svc.sanitize_key_allowed_routes(
                body.allowed_routes,
                docs_enabled=docs_enabled,
                default_if_none=False,
            )
    await db.commit()
    await db.refresh(record)
    return _to_out(record, docs_enabled)


@router.delete("/api/admin/api-keys/{key_id}")
async def delete_api_key(
    key_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Admin = Depends(get_current_admin),
):
    _require_jwt_admin(request)
    result = await db.execute(
        select(ApiKey).where(ApiKey.id == key_id, ApiKey.admin_id == admin.id)
    )
    record = result.scalar_one_or_none()
    if not record:
        raise HTTPException(status_code=404, detail="API key not found")
    await db.delete(record)
    await db.commit()
    return {"detail": "API key deleted"}
