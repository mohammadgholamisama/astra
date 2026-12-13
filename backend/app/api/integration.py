"""Integration API surface for /docs — groups CRUD + panel sub-rank.

Auth: ``X-Api-Key`` or Bearer JWT (same as other admin APIs).
"""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from pydantic import BaseModel, Field

from app.api.deps import get_current_admin
from app.core.database import get_db
from app.models.group import Group, GroupCategory, GroupPanel
from app.models.panel import Panel, PanelType
from app.schemas.group import GroupCreate, GroupOut, GroupPanelLink, GroupUpdate
from app.schemas.integration import (
    IntegrationCategoryGroupItem,
    IntegrationGroupCategoryOut,
    IntegrationGroupCreate,
    IntegrationGroupOut,
    IntegrationGroupPanelOut,
    IntegrationGroupUpdate,
    PanelsSubStatusResponse,
    PanelSubStatusOut,
    UserClientHistoryOut,
    UserSubUpdatesOut,
)
from app.schemas.user import UserResponse
from app.services import panel_sub_status as sub_status_svc
from app.services import user_analytics as user_analytics_svc
from app.services.users import load_user, to_user_response

router = APIRouter(tags=["Integration · API خارجی"])


class PanelTypeInfo(BaseModel):
    type: str = Field(description="مقدار دقیق فیلد `type` هنگام ثبت پنل")
    label: str = Field(description="نام نمایشی")
    description: str = Field(description="توضیح کوتاه برای برنامه‌نویس")


_PANEL_TYPE_DOCS: list[PanelTypeInfo] = [
    PanelTypeInfo(
        type=PanelType.sanaei.value,
        label="سنایی / 3X-UI",
        description="پنل سنایی (3X-UI / x-ui). فیلد type را دقیقاً `sanaei` بگذارید.",
    ),
    PanelTypeInfo(
        type=PanelType.pasarguard.value,
        label="پاسارگاد",
        description="پنل پاسارگاد. فیلد type را دقیقاً `pasarguard` بگذارید.",
    ),
    PanelTypeInfo(
        type=PanelType.marzban.value,
        label="مرزبان",
        description="پنل مرزبان. فیلد type را دقیقاً `marzban` بگذارید.",
    ),
    PanelTypeInfo(
        type=PanelType.rebecca.value,
        label="ربکا",
        description="پنل ربکا. فیلد type را دقیقاً `rebecca` بگذارید.",
    ),
    PanelTypeInfo(
        type=PanelType.guard.value,
        label="گارد",
        description="پنل گارد. فیلد type را دقیقاً `guard` بگذارید.",
    ),
    PanelTypeInfo(
        type=PanelType.astra.value,
        label="آسترا (نود محلی)",
        description="نود Astra خود پنل. فیلد type را دقیقاً `astra` بگذارید.",
    ),
]


def _group_to_integration(g: GroupOut) -> IntegrationGroupOut:
    return IntegrationGroupOut(
        id=int(g.id),
        name=g.name,
        description=g.description,
        is_disabled=bool(g.is_disabled),
        config_tag=g.config_tag or "",
        usage_cost=g.usage_cost,
        order_kind=g.order_kind or "other",
        notices=list(g.notices or []),
        category_id=g.category_id,
        sort_order=int(g.sort_order or 0),
        panels=[
            IntegrationGroupPanelOut(
                panel_id=int(p.panel_id),
                panel_name=p.panel_name,
                panel_type=p.panel_type,
                panel_is_active=bool(p.panel_is_active),
                priority=int(p.priority or 0),
                config=dict(p.config or {}),
            )
            for p in (g.panels or [])
        ],
        created_at=g.created_at,
    )


def _group_to_category_item(g: Group) -> IntegrationCategoryGroupItem:
    notices = g.notices if isinstance(g.notices, list) else []
    return IntegrationCategoryGroupItem(
        id=int(g.id),
        name=g.name,
        description=g.description,
        is_disabled=bool(g.is_disabled),
        config_tag=g.config_tag or "",
        usage_cost=g.usage_cost,
        order_kind=g.order_kind or "other",
        notices=[str(x) for x in notices],
        sort_order=int(g.sort_order or 0),
        panels_count=len(g.panel_links or []),
    )


@router.get(
    "/api/v1/group-categories",
    response_model=list[IntegrationGroupCategoryOut],
    summary="دسته‌بندی گروه‌ها با لیست گروه داخل هر دسته",
    description=(
        "برای فروشگاه/سایت بیرونی: هر آیتم یک دسته است و داخلش `groups[]` دارد.\n\n"
        "- گروه‌های بدون دسته در انتهای لیست با `id: null` و نام «بدون دسته» می‌آیند "
        "(با `include_uncategorized=false` حذف می‌شوند).\n"
        "- با `include_disabled=false` گروه‌های غیرفعال حذف می‌شوند.\n\n"
        "**هدر:** `X-Api-Key: pg_key_…` یا Bearer JWT"
    ),
)
async def v1_list_group_categories(
    include_disabled: bool = Query(
        True, description="اگر false باشد گروه‌های is_disabled از پاسخ حذف می‌شوند"
    ),
    include_uncategorized: bool = Query(
        True, description="اگر true باشد سطل «بدون دسته» هم برگردانده می‌شود"
    ),
    include_empty: bool = Query(
        True, description="اگر false باشد دسته‌های بدون گروه حذف می‌شوند"
    ),
    db: AsyncSession = Depends(get_db),
    _admin=Depends(get_current_admin),
):
    cats = (
        await db.execute(
            select(GroupCategory).order_by(
                GroupCategory.sort_order.asc(), GroupCategory.id.asc()
            )
        )
    ).scalars().all()
    groups = (
        await db.execute(
            select(Group)
            .options(selectinload(Group.panel_links))
            .order_by(Group.sort_order.asc(), Group.id.asc())
        )
    ).scalars().all()

    by_cat: dict[int | None, list[Group]] = {}
    for g in groups:
        if not include_disabled and bool(g.is_disabled):
            continue
        by_cat.setdefault(g.category_id, []).append(g)

    out: list[IntegrationGroupCategoryOut] = []
    for c in cats:
        items = [_group_to_category_item(g) for g in by_cat.get(c.id, [])]
        if not include_empty and not items:
            continue
        out.append(
            IntegrationGroupCategoryOut(
                id=int(c.id),
                name=c.name,
                sort_order=int(c.sort_order or 0),
                groups_count=len(items),
                groups=items,
            )
        )

    if include_uncategorized:
        loose = [_group_to_category_item(g) for g in by_cat.get(None, [])]
        if include_empty or loose:
            out.append(
                IntegrationGroupCategoryOut(
                    id=None,
                    name="بدون دسته",
                    sort_order=10_000,
                    groups_count=len(loose),
                    groups=loose,
                )
            )
    return out


@router.get(
    "/api/v1/groups",
    response_model=list[IntegrationGroupOut],
    summary="استعلام همه گروه‌ها",
    description=(
        "لیست کامل گروه‌های فروش با پنل‌های متصل.\n\n"
        "**هدر:** `X-Api-Key: pg_key_…` یا Bearer JWT"
    ),
)
async def v1_list_groups(
    db: AsyncSession = Depends(get_db),
    _admin=Depends(get_current_admin),
):
    from app.api.groups import _to_out

    result = await db.execute(
        select(Group)
        .options(selectinload(Group.panel_links).selectinload(GroupPanel.panel))
        .order_by(Group.sort_order.asc(), Group.id.asc())
    )
    return [_group_to_integration(_to_out(g)) for g in result.scalars().all()]


@router.get(
    "/api/v1/groups/{group_id}",
    response_model=IntegrationGroupOut,
    summary="استعلام یک گروه",
)
async def v1_get_group(
    group_id: int,
    db: AsyncSession = Depends(get_db),
    _admin=Depends(get_current_admin),
):
    from app.api.groups import _load_group, _to_out

    g = await _load_group(db, group_id)
    if not g:
        raise HTTPException(status_code=404, detail="گروه پیدا نشد")
    return _group_to_integration(_to_out(g))


@router.post(
    "/api/v1/groups",
    response_model=IntegrationGroupOut,
    summary="افزودن گروه",
    description="گروه جدید می‌سازد و در صورت داشتن `panels` آن‌ها را وصل می‌کند.",
)
async def v1_create_group(
    body: IntegrationGroupCreate,
    db: AsyncSession = Depends(get_db),
    _admin=Depends(get_current_admin),
):
    from app.api import groups as groups_api

    created = await groups_api.create_group(
        GroupCreate(
            name=body.name,
            description=body.description,
            is_disabled=body.is_disabled,
            config_tag=body.config_tag,
            usage_cost=body.usage_cost,
            order_kind=body.order_kind,
            notices=body.notices,
            category_id=body.category_id,
            panels=[
                GroupPanelLink(
                    panel_id=p.panel_id, config=p.config, priority=p.priority
                )
                for p in body.panels
            ],
        ),
        db=db,
        _admin=_admin,
    )
    return _group_to_integration(created)


@router.put(
    "/api/v1/groups/{group_id}",
    response_model=IntegrationGroupOut,
    summary="ویرایش گروه",
)
async def v1_update_group(
    group_id: int,
    body: IntegrationGroupUpdate,
    db: AsyncSession = Depends(get_db),
    _admin=Depends(get_current_admin),
):
    from app.api import groups as groups_api

    updated = await groups_api.update_group(
        group_id,
        GroupUpdate(
            name=body.name,
            description=body.description,
            is_disabled=body.is_disabled,
            config_tag=body.config_tag,
            usage_cost=body.usage_cost,
            clear_usage_cost=body.clear_usage_cost,
            order_kind=body.order_kind,
            notices=body.notices,
            category_id=body.category_id,
            clear_category=body.clear_category,
            panels=(
                [
                    GroupPanelLink(
                        panel_id=p.panel_id, config=p.config, priority=p.priority
                    )
                    for p in body.panels
                ]
                if body.panels is not None
                else None
            ),
        ),
        db=db,
        _admin=_admin,
    )
    return _group_to_integration(updated)


@router.delete(
    "/api/v1/groups/{group_id}",
    summary="حذف گروه",
    description="گروه را حذف می‌کند و ریموت‌های مرتبط را از پنل‌ها قطع می‌کند.",
)
async def v1_delete_group(
    group_id: int,
    db: AsyncSession = Depends(get_db),
    _admin=Depends(get_current_admin),
):
    from app.api import groups as groups_api

    return await groups_api.delete_group(group_id, db=db, _admin=_admin)


@router.get(
    "/api/v1/panel-types",
    response_model=list[PanelTypeInfo],
    summary="لیست تایپ‌های مجاز هنگام ثبت پنل",
    description=(
        "قبل از `POST /api/admin/panels` این را بخوانید. "
        "مقدار `type` را **دقیقاً** یکی از این رشته‌ها بگذارید "
        "(مثلاً `sanaei` نه `Sanaei` / `3x-ui`)."
    ),
)
async def v1_panel_types(_admin=Depends(get_current_admin)):
    """Return canonical PanelType values for integrators registering panels."""
    return list(_PANEL_TYPE_DOCS)


class PanelPingOut(BaseModel):
    panel_id: int
    name: str
    success: bool
    latency_ms: int | None = Field(description="زمان پاسخ تست موفق به میلی‌ثانیه")
    duration_ms: int = Field(description="زمان کل آزمون، شامل تلاش مجدد در صورت نیاز")
    via: Literal["astra", "worker"]
    worker_name: str | None = None
    error: str | None = None


@router.get(
    "/api/v1/panels/ping",
    response_model=PanelPingOut,
    summary="تست زنده اتصال پنل با نام",
    description=(
        "همان تست اتصال صفحهٔ پنل‌ها را برای نام ثبت‌شده اجرا می‌کند. "
        "زمان پاسخ برحسب میلی‌ثانیه و مسیر تست (آسترا یا ورکر) برمی‌گردد. "
        "نام ناشناخته ۴۰۴ می‌دهد و شکست تست پنل با success=false گزارش می‌شود."
    ),
)
async def v1_panel_ping(
    name: Annotated[str, Query(min_length=1, max_length=128, description="نام پنل در آسترا")],
    response: Response,
    db: AsyncSession = Depends(get_db),
    _admin=Depends(get_current_admin),
):
    from app.api.panels import probe_registered_panel

    lookup = name.strip()
    if not lookup:
        raise HTTPException(status_code=422, detail="نام پنل را وارد کنید")
    panel = await db.scalar(select(Panel).where(Panel.name == lookup))
    if panel is None:
        raise HTTPException(status_code=404, detail="پنل با این نام پیدا نشد")
    panel_id, panel_name = panel.id, panel.name
    probe = await probe_registered_panel(db, panel)
    response.headers["Cache-Control"] = "no-store"
    success = probe["success"]
    via_worker = probe["via_worker"]
    return PanelPingOut(
        panel_id=panel_id,
        name=panel_name,
        success=success,
        latency_ms=probe["response_ms"] if success else None,
        duration_ms=probe["latency_ms"],
        via="worker" if via_worker else "astra",
        worker_name=probe["worker_name"] if via_worker else None,
        error=probe["error"],
    )


@router.get(
    "/api/v1/panels/sub-status",
    response_model=PanelsSubStatusResponse,
    summary="نتیجه تست و رتبه ساب هر پنل",
    description=(
        "برای هر پنل: کانفیگ‌هایش در ترتیب سراسری ساب، رتبه (`sub_rank`)، "
        "میانگین پینگ تست چنددستگاهی، و خلاصه بهترین/بدترین پینگ.\n\n"
        "اختیاری: `?panel_id=12` فقط همان پنل."
    ),
)
async def v1_panels_sub_status(
    panel_id: int | None = Query(None, description="فیلتر یک پنل"),
    db: AsyncSession = Depends(get_db),
    _admin=Depends(get_current_admin),
):
    return await sub_status_svc.panels_sub_status(db, panel_id=panel_id)


@router.get(
    "/api/v1/panels/{panel_id}/sub-status",
    response_model=PanelSubStatusOut,
    summary="تست و رتبه ساب یک پنل",
)
async def v1_one_panel_sub_status(
    panel_id: int,
    db: AsyncSession = Depends(get_db),
    _admin=Depends(get_current_admin),
):
    res = await sub_status_svc.panels_sub_status(db, panel_id=panel_id)
    if not res.panels:
        raise HTTPException(status_code=404, detail="پنل پیدا نشد")
    return res.panels[0]


@router.get(
    "/api/v1/users/{username}/sub-updates",
    response_model=UserSubUpdatesOut,
    summary="لیست آپدیت‌های ساب کاربر",
    description=(
        "برای یک یوزرنیم سرویس، لیست آپدیت‌های لینک ساب را برمی‌گرداند — "
        "همان منبع آمار کاربران:\n\n"
        "- `updated_at`: زمان آپدیت\n"
        "- `app`: نام اپ (مثل V2Box)\n"
        "- `network`: اینترنت فارسی (مثل ایرانسل)\n\n"
        "اختیاری: `?limit=20` (۱…۱۰۰)."
    ),
)
async def v1_user_sub_updates(
    username: str,
    limit: int = Query(20, ge=1, le=100, description="حداکثر تعداد ردیف"),
    db: AsyncSession = Depends(get_db),
    _admin=Depends(get_current_admin),
):
    payload = await user_analytics_svc.build_user_sub_updates(
        db, username=username, limit=limit
    )
    if payload is None:
        raise HTTPException(status_code=404, detail="کاربر پیدا نشد")
    return payload


@router.get(
    "/api/v1/sub/{sub_token}/sub-updates",
    response_model=UserSubUpdatesOut,
    summary="آپدیت‌های ساب با توکن ساب",
    description=(
        "همان `/api/v1/users/{username}/sub-updates` ولی با توکن ساب "
        "(یا لینک کامل `/sub/TOKEN`). برای پنل فروش/ربات وقتی فقط ساب دارید."
    ),
)
async def v1_sub_token_sub_updates(
    sub_token: str,
    limit: int = Query(20, ge=1, le=100, description="حداکثر تعداد ردیف"),
    db: AsyncSession = Depends(get_db),
    _admin=Depends(get_current_admin),
):
    payload = await user_analytics_svc.build_user_sub_updates(
        db, sub_token=sub_token, limit=limit
    )
    if payload is None:
        raise HTTPException(status_code=404, detail="کاربر پیدا نشد")
    return payload


@router.get(
    "/api/v1/users/{username}/client-history",
    response_model=UserClientHistoryOut,
    summary="پرسشنامه پشتیبانی: دستگاه / برنامه / اینترنت",
    description=(
        "بسته کامل تاریخچه کلاینت یک سرویس برای نمایش در پشتیبانی/پیوی:\n\n"
        "- `devices`: دستگاه‌های دیده‌شده\n"
        "- `apps`: برنامه‌های کلاینت (V2Box و …)\n"
        "- `networks` / `operators`: اینترنت‌ها و اپراتورها\n"
        "- `history`: تایم‌لاین دقیق هر آپدیت ساب\n\n"
        "Lookup با یوزرنیم سرویس. اختیاری: `?limit=50` (۱…۲۰۰)."
    ),
)
async def v1_user_client_history(
    username: str,
    limit: int = Query(50, ge=1, le=200, description="حداکثر ردیف تایم‌لاین"),
    db: AsyncSession = Depends(get_db),
    _admin=Depends(get_current_admin),
):
    payload = await user_analytics_svc.build_user_client_history(
        db, username=username, limit=limit
    )
    if payload is None:
        raise HTTPException(status_code=404, detail="کاربر پیدا نشد")
    return payload


@router.get(
    "/api/v1/sub/{sub_token}/client-history",
    response_model=UserClientHistoryOut,
    summary="پرسشنامه پشتیبانی با توکن ساب",
    description=(
        "همان `/api/v1/users/{username}/client-history` ولی با توکن ساب "
        "یا لینک کامل ساب. برای پنل دیگر وقتی سرویس را با ساب می‌شناسید."
    ),
)
async def v1_sub_token_client_history(
    sub_token: str,
    limit: int = Query(50, ge=1, le=200, description="حداکثر ردیف تایم‌لاین"),
    db: AsyncSession = Depends(get_db),
    _admin=Depends(get_current_admin),
):
    payload = await user_analytics_svc.build_user_client_history(
        db, sub_token=sub_token, limit=limit
    )
    if payload is None:
        raise HTTPException(status_code=404, detail="کاربر پیدا نشد")
    return payload


@router.get(
    "/api/v1/client-history",
    response_model=UserClientHistoryOut,
    summary="پرسشنامه پشتیبانی با سرویس یا ساب",
    description=(
        "Lookup انعطاف‌پذیر: یکی یا هر دو را بدهید.\n\n"
        "- `username` = یوزرنیم سرویس Astra\n"
        "- `sub_token` = توکن ساب یا لینک کامل `/sub/…`\n\n"
        "اگر هر دو داده شود باید به همان کاربر برسند، وگرنه ۴۰۴."
    ),
)
async def v1_client_history_lookup(
    username: str | None = Query(None, description="یوزرنیم سرویس"),
    sub_token: str | None = Query(
        None, description="توکن ساب یا لینک کامل ساب"
    ),
    limit: int = Query(50, ge=1, le=200, description="حداکثر ردیف تایم‌لاین"),
    db: AsyncSession = Depends(get_db),
    _admin=Depends(get_current_admin),
):
    if not (username or "").strip() and not (sub_token or "").strip():
        raise HTTPException(
            status_code=400,
            detail="یکی از username یا sub_token لازم است",
        )
    payload = await user_analytics_svc.build_user_client_history(
        db, username=username, sub_token=sub_token, limit=limit
    )
    if payload is None:
        raise HTTPException(status_code=404, detail="کاربر پیدا نشد")
    return payload


class FullSubscriptionBody(BaseModel):
    enabled: bool = Field(
        ...,
        description="true = ساب کامل (۱۰۰ اول + بقیه). false = فقط سقف ۱۰۰.",
        examples=[True],
    )


class FullSubscriptionOut(BaseModel):
    username: str
    full_subscription: bool
    user: UserResponse | None = None


@router.put(
    "/api/v1/users/{username}/full-subscription",
    response_model=FullSubscriptionOut,
    summary="روشن/خاموش کردن ساب کامل کاربر",
    description=(
        "وقتی `enabled=true` باشد، ساب کاربر بعد از ۱۰۰ کانفیگ مرتب‌شده "
        "(۶۰ مستقیم / ۱۸ تانل / ۲ گیمینگ / ۲۰ چرخشی) بقیه کانفیگ‌ها را هم نشان می‌دهد.\n\n"
        "`enabled=false` دوباره سقف ۱۰۰ را اعمال می‌کند."
    ),
)
async def v1_user_full_subscription(
    username: str,
    body: FullSubscriptionBody,
    db: AsyncSession = Depends(get_db),
    _admin=Depends(get_current_admin),
):
    user = await load_user(db, username)
    if user is None:
        raise HTTPException(status_code=404, detail="کاربر پیدا نشد")
    user.full_subscription = bool(body.enabled)
    await db.commit()
    try:
        from app.api.subscription import invalidate_user_feed_cache

        invalidate_user_feed_cache(int(user.id))
    except Exception:  # noqa: BLE001
        pass
    user = await load_user(db, username)
    return FullSubscriptionOut(
        username=str(user.username),
        full_subscription=bool(getattr(user, "full_subscription", False)),
        user=to_user_response(user),
    )


@router.get(
    "/api/v1/users/{username}/full-subscription",
    response_model=FullSubscriptionOut,
    summary="وضعیت ساب کامل کاربر",
)
async def v1_user_full_subscription_get(
    username: str,
    db: AsyncSession = Depends(get_db),
    _admin=Depends(get_current_admin),
):
    user = await load_user(db, username)
    if user is None:
        raise HTTPException(status_code=404, detail="کاربر پیدا نشد")
    return FullSubscriptionOut(
        username=str(user.username),
        full_subscription=bool(getattr(user, "full_subscription", False)),
        user=to_user_response(user),
    )
