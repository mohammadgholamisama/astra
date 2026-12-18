"""Read-only group coverage. A local account alone never proves remote presence."""
import asyncio
import json
import time
from collections import Counter

from sqlalchemy import String, and_, cast, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import ColumnElement, Select

from app.adapters.http_utils import SHARE_LINK_PREFIXES
from app.models.group import Group, GroupPanel, UserGroup
from app.models.panel import Panel, PanelType
from app.models.user import User, PanelAccount, PanelAccountStatus, UserStatus
from app.services.group_configs import sample_username_for_group


def category_target() -> ColumnElement[bool]:
    return and_(
        User.source_category_id == Group.category_id,
        ~User.username.regexp_match(r"^(ag[0-9]+s[a-zA-Z0-9]+|ag_sample|astra_g[0-9]+_sample)$"),
        ~func.coalesce(User.note, "").like("%نمونه کانفیگ%"),
    )


def eligible_user() -> ColumnElement[bool]:
    return and_(
        User.status.in_((UserStatus.active, UserStatus.on_hold)),
        or_(User.expire.is_(None), User.expire <= 0, User.expire > int(time.time())),
        or_(User.data_limit.is_(None), User.data_limit <= 0,
            func.coalesce(User.used_traffic, 0) < User.data_limit),
    )


def membership_counts() -> Select:
    return (
        select(Group.id, func.count(User.id).label("target"),
               func.count(User.id).filter(UserGroup.id.is_(None)).label("missing"))
        .select_from(Group).outerjoin(User, category_target())
        .outerjoin(UserGroup, and_(UserGroup.group_id == Group.id, UserGroup.user_id == User.id))
        .group_by(Group.id)
    )


_scan_limit = asyncio.Semaphore(2)


async def inventory(panel: Panel, required: set[int]) -> tuple[dict[str, str], bool]:
    from app.adapters.factory import _build_local
    from app.services.panel_account_comparison import remote_accounts

    adapter = _build_local(panel)
    try:
        if panel.type == PanelType.pasarguard:
            rows, total = await remote_accounts(adapter, include_groups=True)
            names = Counter(r["name"] for r in rows)
            return ({r["name"]: r["remote_id"] for r in rows
                     if r["name"] and names[r["name"]] == 1
                     and required.issubset(int(i) for i in r.get("group_ids") or [])},
                    len(rows) == total and "" not in names and bool(required))
        if panel.type == PanelType.sanaei:
            rows = await adapter._raw_inbounds_for_usage()
            names = {}
            for row in rows:
                settings = row.get("settings") or {}
                if isinstance(settings, str):
                    settings = json.loads(settings)
                for client in settings.get("clients", []):
                    if client.get("email"):
                        names[client["email"].strip().lower()] = ""
            return names, bool(rows)
        return {}, False
    finally:
        await adapter.close()


def match_accounts(rows, names: dict[str, str]) -> dict[str, int]:
    owners = Counter(name.strip().lower() for _, name, _ in rows if name)
    expected = set()
    confirmed = set()
    for uid, name, rid in rows:
        expected.add(uid)
        key = (name or "").strip().lower()
        if key and owners[key] == 1 and key in names and (
            not names[key] or not rid or str(rid).lower() == key or str(rid) == names[key]
        ):
            confirmed.add(uid)
    return dict(expected=len(expected), confirmed=len(confirmed),
                unconfirmed=len(expected - confirmed))


async def applying(db: AsyncSession, gid: int) -> bool:
    from app.services.orchestrator import group_resync_in_progress

    if group_resync_in_progress(gid):
        return True
    if db.get_bind().dialect.name != "postgresql":
        return False
    return bool(await db.scalar(text("""
        SELECT EXISTS (SELECT FROM pg_locks WHERE locktype='advisory'
            AND database=(SELECT oid FROM pg_database WHERE datname=current_database())
            AND classid=174951 AND objid=CAST(:gid AS oid) AND objsubid=2 AND granted)
    """), {"gid": gid}))


async def audit_panel(db: AsyncSession, gid: int, pid: int) -> dict:
    if await applying(db, gid):
        return {"busy": True}
    panel = await db.scalar(select(Panel).join(GroupPanel, GroupPanel.panel_id == Panel.id)
                            .where(GroupPanel.group_id == gid, Panel.id == pid))
    if panel is None or not panel.is_active:
        return {"available": False}
    config_query = select(GroupPanel.config).where(
        GroupPanel.group_id == gid, GroupPanel.panel_id == pid
    )
    config = await db.scalar(config_query) or {}
    required = set()
    if panel.type == PanelType.pasarguard:
        required = {int(i) for i in (
            config.get("remote_group_ids") or config.get("group_ids")
            or (panel.meta or {}).get("default_group_ids") or []
        )}
    db.expunge(panel)
    await db.rollback()
    if panel.type == PanelType.astra:
        from app.models.astra_outbound import AstraNodeClient as Client
        names = {email.strip().lower(): str(cid) for email, cid in (await db.execute(
            select(Client.email, Client.id).where(Client.panel_id == pid)
        )).all()}
        complete = True
    else:
        async with _scan_limit:
            names, complete = await asyncio.wait_for(inventory(panel, required), timeout=220)
    if await applying(db, gid):
        return {"busy": True}
    current = await db.scalar(
        select(Panel).join(GroupPanel, GroupPanel.panel_id == Panel.id)
        .join(Group, Group.id == GroupPanel.group_id)
        .where(Group.id == gid, Panel.id == pid, Panel.is_active, ~Group.is_disabled)
    )
    if current is None or config != await db.scalar(config_query) or (
        current.base_url, current.username, current.type
    ) != (
        panel.base_url, panel.username, panel.type
    ):
        return {"available": False}
    has_link = or_(*(func.lower(cast(PanelAccount.links, String)).contains(f'"{prefix}')
                     for prefix in SHARE_LINK_PREFIXES))
    rows = (await db.execute(
        select(User.id, PanelAccount.remote_username, PanelAccount.remote_id,
               and_(PanelAccount.status == PanelAccountStatus.active, has_link))
        .select_from(Group).join(GroupPanel, GroupPanel.group_id == Group.id)
        .join(User, or_(category_target(), User.id.in_(
            select(UserGroup.user_id).where(UserGroup.group_id == gid))))
        .outerjoin(PanelAccount, and_(
            PanelAccount.user_id == User.id, PanelAccount.group_id == gid,
            PanelAccount.panel_id == pid, PanelAccount.status != PanelAccountStatus.deleted))
        .where(Group.id == gid, GroupPanel.panel_id == pid, ~Group.is_disabled,
               User.username != sample_username_for_group(gid),
               ~User.username.startswith(f"ag{gid}s"),
               ~func.coalesce(User.note, "").like("%نمونه کانفیگ%"), eligible_user())
    )).all()
    accounts = [(uid, name, rid) for uid, name, rid, _ in rows]
    return dict(available=True, complete=complete, link_ready=sum(bool(row[3]) for row in rows),
                **match_accounts(accounts, names))
