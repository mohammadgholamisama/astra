"""Admin API — Iran tunnel cluster (free Cloudflare DNS failover)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import oauth2_scheme
from app.core.database import get_db
from app.core.security import decode_token
from app.models.admin import Admin
from app.services import tunnel_cluster as tc

router = APIRouter(tags=["Tunnel Cluster"])


async def get_session_admin_only(
    request: Request,
    token: str | None = Depends(oauth2_scheme),
    db: AsyncSession = Depends(get_db),
) -> Admin:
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
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated"
        )
    payload = decode_token(bearer)
    if not payload or "sub" not in payload:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token"
        )
    result = await db.execute(select(Admin).where(Admin.username == payload["sub"]))
    admin = result.scalar_one_or_none()
    if not admin or not admin.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Admin not found"
        )
    return admin


class SettingsBody(BaseModel):
    api_token: str | None = None
    clear_token: bool = False
    root_domain: str | None = None
    subdomain: str | None = None
    proxied: bool | None = None
    auto_failover: bool | None = None


class EdgeBody(BaseModel):
    id: int | None = None
    name: str = Field(min_length=1, max_length=120)
    ip: str = Field(min_length=3, max_length=64)
    priority: int = Field(default=100, ge=1, le=10_000)
    health_ports: list[int] = Field(default_factory=lambda: [443])
    enabled: bool = True
    note: str = ""


class CfTokenBody(BaseModel):
    api_token: str = ""


@router.get("/api/admin/sub-cluster")
async def get_cluster(
    db: AsyncSession = Depends(get_db),
    _admin: Admin = Depends(get_session_admin_only),
):
    await tc.ensure_seeded(db)
    await db.commit()
    return await tc.snapshot(db)


@router.post("/api/admin/sub-cluster/settings")
async def put_settings(
    body: SettingsBody,
    db: AsyncSession = Depends(get_db),
    _admin: Admin = Depends(get_session_admin_only),
):
    return await tc.save_settings(
        db,
        api_token=body.api_token,
        clear_token=body.clear_token,
        root_domain=body.root_domain,
        subdomain=body.subdomain,
        proxied=body.proxied,
        auto_failover=body.auto_failover,
    )


@router.post("/api/admin/sub-cluster/sync")
@router.post("/api/admin/sub-cluster/test")
async def sync_and_test(
    db: AsyncSession = Depends(get_db),
    _admin: Admin = Depends(get_session_admin_only),
):
    return await tc.sync_and_test(db)


@router.post("/api/admin/sub-cluster/edges")
async def save_edge(
    body: EdgeBody,
    db: AsyncSession = Depends(get_db),
    _admin: Admin = Depends(get_session_admin_only),
):
    return await tc.upsert_edge(
        db,
        edge_id=body.id,
        name=body.name,
        ip=body.ip,
        priority=body.priority,
        health_ports=body.health_ports,
        enabled=body.enabled,
        note=body.note,
    )


@router.delete("/api/admin/sub-cluster/edges/{edge_id}")
async def remove_edge(
    edge_id: int,
    db: AsyncSession = Depends(get_db),
    _admin: Admin = Depends(get_session_admin_only),
):
    return await tc.delete_edge(db, edge_id)


@router.post("/api/admin/sub-cluster/cloudflare/token")
async def save_token_alias(
    body: CfTokenBody,
    db: AsyncSession = Depends(get_db),
    _admin: Admin = Depends(get_session_admin_only),
):
    snap = await tc.save_settings(
        db,
        api_token=body.api_token,
        clear_token=not bool(body.api_token.strip()),
    )
    return {
        "ok": True,
        "message": "توکن ذخیره شد" if body.api_token.strip() else "توکن پاک شد",
        **snap,
    }
