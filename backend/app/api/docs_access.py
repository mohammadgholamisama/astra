"""Admin UI: choose which APIs appear in /docs and are callable via X-Api-Key."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import oauth2_scheme
from app.core.database import get_db
from app.core.security import decode_token
from app.models.admin import Admin
from app.schemas.docs_access import DocsAccessOut, DocsAccessUpdate, DocsRouteOut
from app.services import docs_access as docs_svc

router = APIRouter(tags=["Docs Access"])


async def _session_admin_only(
    request: Request,
    token: str | None = Depends(oauth2_scheme),
    db: AsyncSession = Depends(get_db),
) -> Admin:
    if request.headers.get("X-Api-Key"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "SESSION_REQUIRED",
                "message": "تنظیم مستندات فقط با ورود به پنل",
            },
        )
    auth = request.headers.get("Authorization") or ""
    if auth.lower().startswith("apikey "):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "SESSION_REQUIRED",
                "message": "تنظیم مستندات فقط با ورود به پنل",
            },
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


def _build_out(catalog: list[dict], enabled: list[str]) -> DocsAccessOut:
    enabled_set = set(enabled)
    routes = [
        DocsRouteOut(
            key=str(r["key"]),
            method=str(r["method"]),
            path=str(r["path"]),
            summary=str(r.get("summary") or ""),
            explain=str(r.get("explain") or ""),
            description=str(r.get("description") or ""),
            where=str(r.get("where") or ""),
            category=str(r.get("category") or "سایر"),
            risk=str(r.get("risk") or "read"),
            tags=list(r.get("tags") or []),
            default=bool(r.get("default")),
            enabled=str(r["key"]) in enabled_set,
        )
        for r in catalog
    ]
    return DocsAccessOut(
        routes=routes,
        enabled_keys=list(enabled),
        defaults=list(docs_svc.DEFAULT_ROUTES),
    )


@router.get("/api/admin/docs-access", response_model=DocsAccessOut)
async def get_docs_access(
    db: AsyncSession = Depends(get_db),
    _admin: Admin = Depends(_session_admin_only),
):
    from app.main import app

    enabled = await docs_svc.load_routes(db)
    catalog = docs_svc.catalog_from_app(app)
    return _build_out(catalog, enabled)


@router.put("/api/admin/docs-access", response_model=DocsAccessOut)
async def put_docs_access(
    body: DocsAccessUpdate,
    db: AsyncSession = Depends(get_db),
    _admin: Admin = Depends(_session_admin_only),
):
    from app.main import app

    catalog = docs_svc.catalog_from_app(app)
    valid = {str(r["key"]) for r in catalog}
    unknown = [k for k in body.enabled_keys if k not in valid]
    if unknown:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "UNKNOWN_ROUTES",
                "message": f"{len(unknown)} مسیر ناشناخته",
                "unknown": unknown[:20],
            },
        )
    enabled = await docs_svc.save_routes(db, list(body.enabled_keys))
    return _build_out(catalog, enabled)


@router.post("/api/admin/docs-access/reset-defaults", response_model=DocsAccessOut)
async def reset_docs_access_defaults(
    db: AsyncSession = Depends(get_db),
    _admin: Admin = Depends(_session_admin_only),
):
    from app.main import app

    enabled = await docs_svc.save_routes(db, list(docs_svc.DEFAULT_ROUTES))
    catalog = docs_svc.catalog_from_app(app)
    return _build_out(catalog, enabled)
