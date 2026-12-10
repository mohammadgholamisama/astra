"""Public integration schemas for /docs (X-Api-Key)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field


class IntegrationGroupPanelIn(BaseModel):
    panel_id: int = Field(
        ...,
        ge=1,
        description="شناسه عددی پنل Astra (integer ≥ 1). از GET /api/v1/panels/sub-status یا UI پنل‌ها بگیرید.",
        examples=[12],
    )
    config: dict[str, Any] = Field(
        default_factory=dict,
        description="تنظیمات اتصال گروه↔پنل به‌صورت JSON آزاد (معمولاً {}). طول کلید/مقدار محدود به ظرفیت DB است.",
        examples=[{}],
    )
    priority: int = Field(
        default=0,
        ge=0,
        le=10_000,
        description="اولویت داخل گروه (integer 0…10000). عدد کوچک‌تر = اولویت بالاتر.",
        examples=[0],
    )


class IntegrationGroupCreate(BaseModel):
    name: str = Field(
        ...,
        min_length=3,
        max_length=64,
        description="نام یکتای گروه. string؛ طول ۳…۶۴؛ فقط یکتایی در کل سیستم.",
        examples=["gold-30day"],
    )
    description: str | None = Field(
        default=None,
        max_length=2000,
        description="توضیح اختیاری گروه. string|null؛ حداکثر حدود ۲۰۰۰ کاراکتر.",
        examples=["پلن ۳۰ روزه ویژه فروشگاه"],
    )
    is_disabled: bool = Field(
        default=False,
        description="اگر true باشد گروه غیرفعال است و در فروش/ساب استفاده نمی‌شود. boolean.",
        examples=[False],
    )
    config_tag: str = Field(
        default="",
        max_length=200,
        description="برچسب اختیاری برای فیلتر/اتوماسیون. string؛ حداکثر ۲۰۰ کاراکتر.",
        examples=[""],
    )
    usage_cost: float | None = Field(
        default=None,
        ge=0,
        le=1_000_000,
        description="ضریب/هزینه مصرف اختیاری. number|null؛ اعشار مجاز؛ ۰…۱۰۰۰۰۰۰. null = بدون مقدار.",
        examples=[5.5],
    )
    order_kind: Literal["direct", "tunnel", "gaming", "other"] = Field(
        default="other",
        description="نوع ترتیب در ساب: فقط یکی از `direct` | `tunnel` | `gaming` | `other`.",
        examples=["direct"],
    )
    notices: list[str] = Field(
        default_factory=list,
        description="لیست اعلان‌های متنی برای کاربر/فروشگاه. array[string]؛ هر آیتم معمولاً ≤500 کاراکتر.",
        examples=[["حجم مشترک بین پنل‌ها"]],
    )
    category_id: int | None = Field(
        default=None,
        ge=1,
        description="شناسه دسته فروش (اگر دارید). integer|null ≥ 1.",
        examples=[None],
    )
    panels: list[IntegrationGroupPanelIn] = Field(
        default_factory=list,
        description="پنل‌هایی که به این گروه وصل می‌شوند. array؛ می‌تواند خالی باشد و بعداً با PUT پر شود.",
    )

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "name": "gold-30day",
                    "description": "پلن ۳۰ روزه",
                    "is_disabled": False,
                    "config_tag": "",
                    "usage_cost": 100,
                    "order_kind": "direct",
                    "notices": ["حجم مشترک"],
                    "category_id": None,
                    "panels": [{"panel_id": 12, "config": {}, "priority": 0}],
                }
            ]
        }
    }


class IntegrationGroupUpdate(BaseModel):
    name: str | None = Field(
        default=None,
        min_length=3,
        max_length=64,
        description="نام جدید گروه. string|null؛ ۳…۶۴. null = بدون تغییر.",
    )
    description: str | None = Field(
        default=None,
        max_length=2000,
        description="توضیح جدید. string|null.",
    )
    is_disabled: bool | None = Field(
        default=None,
        description="فعال/غیرفعال. boolean|null.",
    )
    config_tag: str | None = Field(
        default=None,
        max_length=200,
        description="برچسب. string|null؛ حداکثر ۲۰۰.",
    )
    usage_cost: float | None = Field(
        default=None,
        ge=0,
        le=1_000_000,
        description="هزینه مصرف. number|null؛ اعشار مجاز. برای پاک کردن از clear_usage_cost=true استفاده کنید.",
        examples=[5.5],
    )
    clear_usage_cost: bool | None = Field(
        default=None,
        description="اگر true باشد usage_cost را null می‌کند. boolean|null.",
    )
    order_kind: Literal["direct", "tunnel", "gaming", "other"] | None = Field(
        default=None,
        description="نوع ترتیب. یکی از direct|tunnel|gaming|other یا null.",
    )
    notices: list[str] | None = Field(
        default=None,
        description="جایگزینی کامل لیست اعلان‌ها. array[string]|null.",
    )
    category_id: int | None = Field(
        default=None,
        ge=1,
        description="دسته فروش. integer|null.",
    )
    clear_category: bool | None = Field(
        default=None,
        description="اگر true باشد category_id پاک می‌شود. boolean|null.",
    )
    panels: list[IntegrationGroupPanelIn] | None = Field(
        default=None,
        description="اگر ارسال شود لیست پنل‌های گروه جایگزین می‌شود. array|null.",
    )

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "name": "gold-30day-v2",
                    "is_disabled": False,
                    "order_kind": "tunnel",
                    "panels": [{"panel_id": 12, "config": {}, "priority": 1}],
                }
            ]
        }
    }


class IntegrationGroupPanelOut(BaseModel):
    panel_id: int = Field(..., description="شناسه پنل. integer.")
    panel_name: str | None = Field(default=None, description="نام نمایشی پنل. string|null.")
    panel_type: str | None = Field(
        default=None,
        description="نوع پنل (مثلاً marzban / sanaei / …). string|null.",
    )
    panel_is_active: bool = Field(default=True, description="آیا پنل فعال است. boolean.")
    priority: int = Field(default=0, description="اولویت داخل گروه. integer.")
    config: dict[str, Any] = Field(
        default_factory=dict,
        description="تنظیمات اتصال. object.",
    )


class IntegrationGroupOut(BaseModel):
    id: int = Field(..., description="شناسه گروه. integer.")
    name: str = Field(..., description="نام گروه. string ۳…۶۴.")
    description: str | None = Field(default=None, description="توضیح. string|null.")
    is_disabled: bool = Field(default=False, description="غیرفعال بودن. boolean.")
    config_tag: str = Field(default="", description="برچسب. string ≤200.")
    usage_cost: float | None = Field(
        default=None, description="هزینه مصرف. number|null (اعشار مجاز)."
    )
    order_kind: str = Field(default="other", description="direct|tunnel|gaming|other.")
    notices: list[str] = Field(default_factory=list, description="اعلان‌ها. array[string].")
    category_id: int | None = Field(default=None, description="دسته فروش. integer|null.")
    sort_order: int = Field(default=0, description="ترتیب نمایش در UI. integer.")
    panels: list[IntegrationGroupPanelOut] = Field(
        default_factory=list,
        description="پنل‌های متصل. array.",
    )
    created_at: datetime | None = Field(
        default=None,
        description="زمان ساخت (ISO-8601 UTC). string datetime|null.",
    )


class IntegrationCategoryGroupItem(BaseModel):
    """گروه داخل درخت دسته — سبک، برای نمایش فروشگاه."""

    id: int = Field(..., description="شناسه گروه. integer.")
    name: str = Field(..., description="نام گروه. string.")
    description: str | None = Field(default=None, description="توضیح. string|null.")
    is_disabled: bool = Field(default=False, description="اگر true در فروشگاه مخفی کنید.")
    config_tag: str = Field(default="", description="برچسب. string.")
    usage_cost: float | None = Field(default=None, description="هزینه/ضریب مصرف. number|null.")
    order_kind: str = Field(default="other", description="direct|tunnel|gaming|other.")
    notices: list[str] = Field(default_factory=list, description="اعلان‌ها.")
    sort_order: int = Field(default=0, description="ترتیب داخل دسته.")
    panels_count: int = Field(default=0, description="تعداد پنل وصل‌شده.")


class IntegrationGroupCategoryOut(BaseModel):
    """یک دسته فروش + لیست گروه‌های داخلش."""

    id: int | None = Field(
        default=None,
        description="شناسه دسته. integer؛ برای «بدون دسته» برابر null است.",
    )
    name: str = Field(..., description="نام دسته. string.")
    sort_order: int = Field(default=0, description="ترتیب نمایش دسته‌ها.")
    groups_count: int = Field(default=0, description="تعداد گروه داخل این دسته.")
    groups: list[IntegrationCategoryGroupItem] = Field(
        default_factory=list,
        description="گروه‌های همین دسته، مرتب‌شده.",
    )

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "id": 2,
                    "name": "ویژه",
                    "sort_order": 1,
                    "groups_count": 1,
                    "groups": [
                        {
                            "id": 7,
                            "name": "gold-30day",
                            "description": "پلن ۳۰ روزه",
                            "is_disabled": False,
                            "config_tag": "",
                            "usage_cost": 100,
                            "order_kind": "direct",
                            "notices": ["حجم مشترک"],
                            "sort_order": 10,
                            "panels_count": 3,
                        }
                    ],
                }
            ]
        }
    }

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "id": 7,
                    "name": "gold-30day",
                    "description": "پلن ۳۰ روزه",
                    "is_disabled": False,
                    "config_tag": "",
                    "usage_cost": 100,
                    "order_kind": "direct",
                    "notices": ["حجم مشترک"],
                    "category_id": None,
                    "sort_order": 10,
                    "panels": [
                        {
                            "panel_id": 12,
                            "panel_name": "DE-1",
                            "panel_type": "marzban",
                            "panel_is_active": True,
                            "priority": 0,
                            "config": {},
                        }
                    ],
                    "created_at": "2026-03-20T12:00:00Z",
                }
            ]
        }
    }


class PanelConfigTestOut(BaseModel):
    """One share-link fingerprint belonging to a panel."""

    host: str = Field(..., description="هاست کانفیگ. string.")
    port: int = Field(..., description="پورت. integer 1…65535.")
    match_host: str = Field(default="", description="هاست نرمال‌شده برای match. string.")
    label: str | None = Field(default=None, description="برچسب نمایشی. string|null.")
    protocol: str | None = Field(default=None, description="پروتکل (vless/vmess/…). string|null.")
    sub_rank: int = Field(
        ...,
        description="رتبه ۱-based در ترتیب سراسری ساب (عدد کوچک‌تر = بالاتر در /sub). integer ≥ 1.",
    )
    avg_ping_ms: float | None = Field(
        default=None,
        description="میانگین پینگ چنددستگاهی بر حسب ms. number|null؛ null = هنوز تست نشده.",
    )
    device_count: int | None = Field(
        default=None,
        description="تعداد دستگاه‌های شرکت‌کننده در میانگین. integer|null.",
    )
    tested: bool = Field(default=False, description="آیا حداقل یک تست ثبت شده. boolean.")
    hidden: bool = Field(default=False, description="مخفی در ساب. boolean.")
    group_names: list[str] = Field(
        default_factory=list,
        description="نام گروه‌هایی که این کانفیگ در آن‌ها دیده می‌شود. array[string].",
    )
    category_name: str | None = Field(default=None, description="نام دسته. string|null.")
    flag: str | None = Field(default=None, description="کد/پرچم کشور. string|null.")


class PanelSubStatusOut(BaseModel):
    panel_id: int = Field(..., description="شناسه پنل. integer.")
    name: str = Field(..., description="نام پنل. string.")
    type: str = Field(..., description="نوع پنل. string.")
    is_active: bool = Field(..., description="فعال بودن پنل. boolean.")
    worker_id: int | None = Field(default=None, description="ورکر مسئول. integer|null.")
    worker_name: str | None = Field(default=None, description="نام ورکر. string|null.")
    configs_count: int = Field(default=0, description="تعداد کانفیگ‌های دیده‌شده. integer.")
    tested_count: int = Field(default=0, description="تعداد تست‌شده. integer.")
    best_ping_ms: float | None = Field(default=None, description="بهترین پینگ ms. number|null.")
    worst_ping_ms: float | None = Field(default=None, description="بدترین پینگ ms. number|null.")
    best_sub_rank: int | None = Field(
        default=None,
        description="بهترین (کوچک‌ترین) رتبهٔ کانفیگ این پنل در ساب. integer|null.",
    )
    configs: list[PanelConfigTestOut] = Field(
        default_factory=list,
        description="جزئیات هر کانفیگ. array.",
    )


class PanelsSubStatusResponse(BaseModel):
    total_panels: int = Field(..., description="تعداد پنل‌های برگشتی. integer.")
    total_ordered_configs: int = Field(
        ...,
        description="تعداد کل کانفیگ‌های مرتب‌شده در ساب. integer.",
    )
    panels: list[PanelSubStatusOut] = Field(
        ...,
        description="وضعیت هر پنل. array.",
    )

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "total_panels": 1,
                    "total_ordered_configs": 2,
                    "panels": [
                        {
                            "panel_id": 12,
                            "name": "DE-1",
                            "type": "marzban",
                            "is_active": True,
                            "worker_id": 3,
                            "worker_name": "eu-1",
                            "configs_count": 2,
                            "tested_count": 2,
                            "best_ping_ms": 42.5,
                            "worst_ping_ms": 88.0,
                            "best_sub_rank": 1,
                            "configs": [
                                {
                                    "host": "de1.example.com",
                                    "port": 443,
                                    "match_host": "de1.example.com",
                                    "label": "DE-VIP",
                                    "protocol": "vless",
                                    "sub_rank": 1,
                                    "avg_ping_ms": 42.5,
                                    "device_count": 4,
                                    "tested": True,
                                    "hidden": False,
                                    "group_names": ["gold-30day"],
                                    "category_name": None,
                                    "flag": "DE",
                                }
                            ],
                        }
                    ],
                }
            ]
        }
    }


class UserSubUpdateItem(BaseModel):
    """One subscription open/update event (same precision as user analytics)."""

    updated_at: str | None = Field(
        default=None,
        description="زمان آپدیت ساب (ISO-8601 UTC). string|null.",
        examples=["2026-12-05T06:21:44.120000+00:00"],
    )
    app: str = Field(
        ...,
        description="نام اپلیکیشن کلاینت (مثل V2Box / Streisand / Hiddify).",
        examples=["V2Box"],
    )
    network: str = Field(
        ...,
        description="نام اینترنت/اپراتور فارسی (مثل ایرانسل، همراه اول).",
        examples=["ایرانسل"],
    )
    operator: str = Field(
        default="other",
        description="کد اپراتور: irancell|mci|rightel|shatel|tci|other.",
        examples=["irancell"],
    )
    ip: str | None = Field(
        default=None,
        description="IP عمومی کاربر هنگام آپدیت. string|null.",
        examples=["5.112.10.20"],
    )
    device: str | None = Field(
        default=None,
        description="برچسب دستگاه. string|null.",
        examples=["Samsung Galaxy S23"],
    )
    os: str | None = Field(
        default=None,
        description="سیستم‌عامل. string|null.",
        examples=["Android 14"],
    )
    channel: str | None = Field(
        default=None,
        description="کانال: app|browser|…. string|null.",
        examples=["app"],
    )


class UserSubUpdatesOut(BaseModel):
    username: str = Field(..., description="یوزرنیم Astra. string.", examples=["shop_user_12"])
    display_name: str | None = Field(
        default=None,
        description="نام نمایشی. string|null.",
        examples=["علی"],
    )
    sub_token: str | None = Field(
        default=None,
        description="توکن ساب کاربر. string|null.",
        examples=["AbCdEf..."],
    )
    latest: UserSubUpdateItem | None = Field(
        default=None,
        description="آخرین آپدیت واقعی ساب (IP عمومی). object|null.",
    )
    updates: list[UserSubUpdateItem] = Field(
        default_factory=list,
        description="لیست آپدیت‌های اخیر (جدید→قدیم). array.",
    )
    count: int = Field(default=0, description="تعداد آیتم‌های updates. integer.")

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "username": "shop_user_12",
                    "display_name": "علی",
                    "sub_token": "AbCdEf...",
                    "latest": {
                        "updated_at": "2026-12-05T06:21:44.120000+00:00",
                        "app": "V2Box",
                        "network": "ایرانسل",
                        "operator": "irancell",
                        "ip": "5.112.10.20",
                        "device": "Samsung Galaxy S23",
                        "os": "Android 14",
                        "channel": "app",
                    },
                    "updates": [
                        {
                            "updated_at": "2026-12-05T06:21:44.120000+00:00",
                            "app": "V2Box",
                            "network": "ایرانسل",
                            "operator": "irancell",
                            "ip": "5.112.10.20",
                            "device": "Samsung Galaxy S23",
                            "os": "Android 14",
                            "channel": "app",
                        },
                        {
                            "updated_at": "2026-12-04T18:02:11.000000+00:00",
                            "app": "Streisand",
                            "network": "همراه اول",
                            "operator": "mci",
                            "ip": "91.99.10.3",
                            "device": "iPhone 15",
                            "os": "iOS 18",
                            "channel": "app",
                        },
                    ],
                    "count": 2,
                }
            ]
        }
    }


class ClientProfileItem(BaseModel):
    """Aggregated device / app / network sighting."""

    key: str = Field(..., description="کلید یکتا داخل kind. string.")
    label: str = Field(..., description="برچسب نمایشی فارسی/انگلیسی. string.")
    detail: str | None = Field(default=None, description="جزئیات کمکی. string|null.")
    hit_count: int = Field(default=0, description="تعداد مشاهده. integer.")
    first_seen_at: str | None = Field(
        default=None, description="اولین مشاهده ISO-8601. string|null."
    )
    last_seen_at: str | None = Field(
        default=None, description="آخرین مشاهده ISO-8601. string|null."
    )
    channel: str | None = Field(
        default=None, description="فقط برای apps: app|browser. string|null."
    )


class ClientProfileGroup(BaseModel):
    count: int = Field(default=0, description="تعداد آیتم‌ها. integer.")
    items: list[ClientProfileItem] = Field(default_factory=list)


class ClientHistoryItem(BaseModel):
    """One timeline row: device + app + internet together."""

    seen_at: str | None = Field(default=None, description="زمان مشاهده. string|null.")
    app: str = Field(..., description="نام برنامه کلاینت.")
    network: str = Field(..., description="اینترنت/اپراتور فارسی.")
    operator: str = Field(default="other", description="کد اپراتور.")
    ip: str | None = Field(default=None, description="IP عمومی. string|null.")
    device: str | None = Field(default=None, description="برچسب دستگاه. string|null.")
    device_brand: str | None = Field(default=None)
    device_model: str | None = Field(default=None)
    os: str | None = Field(default=None)
    browser: str | None = Field(default=None)
    channel: str | None = Field(default=None)
    channel_label: str | None = Field(default=None)
    country: str | None = Field(default=None)
    ip_ok: bool = Field(default=False)


class ClientServiceRef(BaseModel):
    username: str = Field(..., description="یوزرنیم سرویس Astra.")
    category_id: int | None = Field(
        default=None, description="شناسه دسته فروش (سرویس). integer|null."
    )
    category_name: str | None = Field(
        default=None, description="نام دسته فروش. string|null."
    )


class ClientHistorySummary(BaseModel):
    devices: int = 0
    apps: int = 0
    networks: int = 0
    operators: int = 0
    history: int = 0
    last_seen_at: str | None = None


class UserClientHistoryOut(BaseModel):
    """پرسشنامه پشتیبانی: دستگاه‌ها + برنامه‌ها + اینترنت‌ها + تایم‌لاین."""

    username: str
    display_name: str | None = None
    status: str | None = None
    sub_token: str = Field(..., description="توکن ساب برای lookup پنل خارجی.")
    subscription_url: str | None = Field(
        default=None, description="لینک کامل ساب. string|null."
    )
    service: ClientServiceRef
    summary: ClientHistorySummary
    latest: ClientHistoryItem | None = None
    devices: ClientProfileGroup
    apps: ClientProfileGroup
    networks: ClientProfileGroup
    operators: ClientProfileGroup
    brands: ClientProfileGroup
    operating_systems: ClientProfileGroup
    history: list[ClientHistoryItem] = Field(default_factory=list)
    note: str | None = None

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "username": "shop_user_12",
                    "display_name": "علی",
                    "status": "active",
                    "sub_token": "AbCdEf...",
                    "subscription_url": "https://example.com/sub/AbCdEf...",
                    "service": {
                        "username": "shop_user_12",
                        "category_id": 3,
                        "category_name": "ماهانه ۳۰ گیگ",
                    },
                    "summary": {
                        "devices": 2,
                        "apps": 2,
                        "networks": 2,
                        "operators": 2,
                        "history": 12,
                        "last_seen_at": "2026-12-05T06:21:44+00:00",
                    },
                    "latest": {
                        "seen_at": "2026-12-05T06:21:44+00:00",
                        "app": "V2Box",
                        "network": "ایرانسل",
                        "operator": "irancell",
                        "ip": "5.112.10.20",
                        "device": "Samsung Galaxy S23",
                        "os": "Android 14",
                        "channel": "app",
                        "ip_ok": True,
                    },
                    "devices": {
                        "count": 1,
                        "items": [
                            {
                                "key": "v2box|ua…",
                                "label": "Samsung Galaxy S23",
                                "hit_count": 8,
                                "last_seen_at": "2026-12-05T06:21:44+00:00",
                            }
                        ],
                    },
                    "apps": {
                        "count": 1,
                        "items": [
                            {
                                "key": "v2box",
                                "label": "V2Box",
                                "hit_count": 8,
                                "channel": "app",
                            }
                        ],
                    },
                    "networks": {
                        "count": 1,
                        "items": [
                            {
                                "key": "irancell",
                                "label": "ایرانسل",
                                "hit_count": 8,
                            }
                        ],
                    },
                    "operators": {"count": 1, "items": []},
                    "brands": {"count": 1, "items": []},
                    "operating_systems": {"count": 1, "items": []},
                    "history": [],
                    "note": "پرسشنامه پشتیبانی…",
                }
            ]
        }
    }
