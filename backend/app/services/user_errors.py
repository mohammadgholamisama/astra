"""Shared queries for live user provisioning errors."""

from sqlalchemy import and_, func, not_, or_, select

from app.models.panel import Panel
from app.models.user import PanelAccount, PanelAccountStatus, User, UserStatus


def active_user_clause(now_ts: int):
    """Match UI: status=active and not time-expired."""
    return and_(
        User.status == UserStatus.active,
        or_(
            User.expire.is_(None),
            User.expire <= 0,
            User.expire > int(now_ts),
        ),
    )


def _db_busy_error_sql():
    """Postgres/pool saturation on master or node — transient, not a panel fault."""
    msg = PanelAccount.error_message
    return or_(
        msg.ilike("%timeout waiting for panel response%"),
        msg.ilike("%connecttimeout%"),
        msg.ilike("%pooltimeout%"),
        msg.ilike("%worker unreachable%"),
        msg.ilike("%too many clients%"),
        msg.ilike("%remaining connection slots%"),
        msg.ilike("%queuepool%"),
        msg.ilike("%Too many open files%"),
        msg.ilike("%connection is closed%"),
        msg.ilike("%PendingRollback%"),
    )


def actionable_account():
    return and_(
        PanelAccount.status == PanelAccountStatus.error,
        Panel.is_active.is_(True),
        # Sticky «error but already has links» is not incomplete.
        or_(
            PanelAccount.links.is_(None),
            PanelAccount.links == [],
        ),
        or_(
            PanelAccount.error_message.is_(None),
            PanelAccount.error_message == "",
            and_(
                PanelAccount.error_message != "ASTRA_QUOTA_FROZEN",
                not_(_db_busy_error_sql()),
            ),
        ),
    )


def user_error_counts(now_ts: int):
    return (
        select(
            func.count(func.distinct(User.id)).label("users_err"),
            func.count(func.distinct(PanelAccount.id)).label("sync_err"),
        )
        .select_from(PanelAccount)
        .join(Panel, Panel.id == PanelAccount.panel_id)
        .join(User, User.id == PanelAccount.user_id)
        .where(active_user_clause(now_ts), actionable_account())
    )
