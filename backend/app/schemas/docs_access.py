from pydantic import BaseModel, Field


class DocsRouteOut(BaseModel):
    key: str = Field(description="مثل GET /api/user/{username}")
    method: str
    path: str
    summary: str = ""
    explain: str = Field(
        default="",
        description="یک جملهٔ فارسی کوتاه: این API چه کار می‌کند",
    )
    description: str = Field(
        default="",
        description="توضیح فارسی کامل: کاربرد + ورودی/خروجی",
    )
    where: str = Field(default="", description="کجا در پنل/فروشگاه استفاده می‌شود")
    category: str = Field(default="سایر", description="دسته برای گروه‌بندی UI")
    risk: str = Field(
        default="read",
        description="read | write | danger — شدت اثر روی پنل",
    )
    tags: list[str] = Field(default_factory=list)
    default: bool = False
    enabled: bool = False


class DocsAccessOut(BaseModel):
    routes: list[DocsRouteOut]
    enabled_keys: list[str]
    defaults: list[str]
    docs_url: str = "/docs"
    note: str = (
        "موارد خاموش در /docs دیده نمی‌شوند و با X-Api-Key هم مسدودند (۴۰۳). "
        "ورود پنل (JWT) همچنان به همه APIها دسترسی دارد."
    )


class DocsAccessUpdate(BaseModel):
    enabled_keys: list[str] = Field(
        default_factory=list,
        description="لیست کلیدهای METHOD /path که باید عمومی شوند",
    )
