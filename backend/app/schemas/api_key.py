from datetime import datetime

from pydantic import BaseModel, Field, field_validator

from app.schemas.common import ORMModel


def _clean_route_list(v: list[str] | None) -> list[str] | None:
    if v is None:
        return None
    out: list[str] = []
    seen: set[str] = set()
    for raw in v:
        s = str(raw or "").strip()
        if " " not in s:
            continue
        method, path = s.split(" ", 1)
        method = method.strip().upper()
        path = path.strip()
        if not method or not path.startswith("/"):
            continue
        key = f"{method} {path.rstrip('/') if len(path) > 1 else path}"
        if key in seen:
            continue
        seen.add(key)
        out.append(key)
    return out


class ApiKeyCreate(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    note: str | None = None
    expires_at: datetime | None = None
    # Omit → shop/bot safe defaults. Explicit list → only those routes.
    allowed_routes: list[str] | None = None

    @field_validator("allowed_routes", mode="before")
    @classmethod
    def _v_routes(cls, v):  # noqa: ANN001
        if v is None:
            return None
        if not isinstance(v, list):
            raise ValueError("allowed_routes must be a list")
        return _clean_route_list([str(x) for x in v])


class ApiKeyUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    note: str | None = None
    is_active: bool | None = None
    expires_at: datetime | None = None
    allowed_routes: list[str] | None = None

    @field_validator("allowed_routes", mode="before")
    @classmethod
    def _v_routes(cls, v):  # noqa: ANN001
        if v is None:
            return None
        if not isinstance(v, list):
            raise ValueError("allowed_routes must be a list")
        return _clean_route_list([str(x) for x in v])


class ApiKeyOut(ORMModel):
    id: int
    name: str
    key_prefix: str
    note: str | None
    is_active: bool
    expires_at: datetime | None
    created_at: datetime
    allowed_routes: list[str] | None = None
    # Effective count after hard-deny + docs ceiling (filled by API).
    scope_count: int = 0
    scope_mode: str = "custom"  # custom | defaults | inherit_docs | empty


class ApiKeyCreated(ApiKeyOut):
    key: str  # shown once


class ApiKeyScopeOption(BaseModel):
    key: str
    method: str
    path: str
    summary: str
    explain: str = ""
    category: str = "سایر"
    risk: str = "read"
    default: bool = False
    docs_enabled: bool = True


class ApiKeyScopeCatalog(BaseModel):
    routes: list[ApiKeyScopeOption]
    defaults: list[str]
    docs_enabled_keys: list[str]
    note: str = (
        "فقط APIهای لازم فروشگاه/ربات اینجا هستند. "
        "هر تیک = همان endpoint دقیق (متد + مسیر). "
        "مسیرهای پنل، تنظیمات، کلیدها و بک‌آپ برای توکن همیشه مسدودند."
    )
