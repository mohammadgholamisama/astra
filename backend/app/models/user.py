import enum
import secrets
from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    event,
    func,
    inspect,
    select,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.core.types import JSONType


class UserStatus(str, enum.Enum):
    active = "active"
    disabled = "disabled"
    limited = "limited"
    expired = "expired"
    on_hold = "on_hold"


class PanelAccountStatus(str, enum.Enum):
    pending = "pending"
    active = "active"
    error = "error"
    deleted = "deleted"


def generate_sub_token() -> str:
    return secrets.token_urlsafe(24)


class UsernameClaim(Base):
    """Serialize creates and keep the name reserved until remote deletion."""
    __tablename__ = "username_claims"

    name: Mapped[str] = mapped_column(String(32), primary_key=True)
    reset_until: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    jobs: Mapped[list | None] = mapped_column(JSONType, nullable=True)
    due: Mapped[int | None] = mapped_column(BigInteger, nullable=True, index=True)


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    display_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[UserStatus] = mapped_column(
        Enum(UserStatus, name="user_status", native_enum=False),
        default=UserStatus.active,
        index=True,
    )
    data_limit: Mapped[int] = mapped_column(BigInteger, default=0)
    used_traffic: Mapped[int] = mapped_column(BigInteger, default=0)
    lifetime_used_traffic: Mapped[int] = mapped_column(BigInteger, default=0)
    expire: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # Seconds of validity after first use. Used while status=on_hold (expire=0).
    on_hold_expire_duration: Mapped[int] = mapped_column(Integer, default=0)
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # When False, subscription omits settings «تبلیغ اول» (promo_config_text).
    # Default True — existing users keep the first promo unless opted out at create.
    include_promo_first: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="1", nullable=False
    )
    # When True: keep the curated first 100 (60/18/2/20) then append every
    # remaining config so the subscription is not capped at SUB_MAX_CONFIGS.
    full_subscription: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    sub_token: Mapped[str] = mapped_column(String(64), unique=True, index=True, default=generate_sub_token)
    data_limit_reset_strategy: Mapped[str] = mapped_column(String(32), default="no_reset")
    proxy_settings: Mapped[dict] = mapped_column(JSONType, default=dict)
    # When set, user tracks this sales category: group membership auto-syncs
    # when groups are added/removed/moved in the category (sub updates safely).
    source_category_id: Mapped[int | None] = mapped_column(
        ForeignKey("group_categories.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        default=None,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    limited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    groups = relationship(
        "Group",
        secondary="user_groups",
        back_populates="users",
        order_by="UserGroup.sort_order, UserGroup.id",
    )
    panel_accounts = relationship("PanelAccount", back_populates="user", cascade="all, delete-orphan")


@event.listens_for(User, "before_insert")
def _reserve_username(mapper, connection, user):
    connection.execute(UsernameClaim.__table__.insert().values(name=user.username.lower()))


@event.listens_for(User, "after_delete")
def _release_username(mapper, connection, user):
    name = user.username.lower()
    # Legacy databases may contain multiple spellings. Never merge those users.
    connection.execute(UsernameClaim.__table__.delete().where(
        UsernameClaim.name == name, UsernameClaim.due.is_(None),
        ~select(User.id).where(func.lower(User.username) == name).exists(),
    ))


@event.listens_for(User, "before_insert")
@event.listens_for(User, "before_update")
def _record_quota_exhaustion(mapper, connection, user):
    if inspect(user).attrs.status.history.has_changes():
        user.limited_at = datetime.now(timezone.utc) if user.status == UserStatus.limited else None


@event.listens_for(User, "before_update")
def _keep_published_usage_floor(mapper, connection, user):
    """Serialize competing meter increases. Explicit quota resets can decrease usage."""
    state = inspect(user)
    if state.session is not None and user.id in state.session.info.get("locked_usage_users", ()):
        return
    history = state.attrs.used_traffic.history
    if not history.added or not history.deleted:
        return
    previous = int(history.deleted[0] or 0)
    if int(user.used_traffic or 0) <= previous:
        return
    stored = connection.scalar(
        select(User.used_traffic).where(User.id == user.id).with_for_update()
    )
    if stored is not None:
        # A concurrent reset invalidates a sample from the previous period.
        user.used_traffic = stored if stored < previous else max(stored, user.used_traffic)


class PanelRemoval(Base):
    """Keep the original panel and credentials until remote cleanup finishes."""
    __tablename__ = "panel_removals"

    panel_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    due: Mapped[int] = mapped_column(BigInteger, index=True)


class GroupRemoteCut(Base):
    """Committed intent survives group deletion and background restarts."""
    __tablename__ = "group_remote_cuts"

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(Integer)
    user_id: Mapped[int] = mapped_column(Integer)
    panel_id: Mapped[int] = mapped_column(Integer)
    group_id: Mapped[int] = mapped_column(Integer)
    name: Mapped[str] = mapped_column(String(128))
    remote_id: Mapped[str | None] = mapped_column(String(128))
    endpoint: Mapped[str] = mapped_column(Text)
    due: Mapped[int] = mapped_column(BigInteger, index=True)


class PanelAccount(Base):
    __tablename__ = "panel_accounts"
    # One remote user per (Astra user × panel × sales group) so coefficients
    # and tags stay accurate when several groups share the same panel.
    __table_args__ = (
        UniqueConstraint("user_id", "panel_id", "group_id", name="uq_user_panel_group"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    panel_id: Mapped[int] = mapped_column(ForeignKey("panels.id", ondelete="CASCADE"), index=True)
    # Astra sales group this remote account belongs to (required for multi-group panels).
    group_id: Mapped[int | None] = mapped_column(
        ForeignKey("groups.id", ondelete="SET NULL"), nullable=True, index=True
    )
    remote_username: Mapped[str | None] = mapped_column(String(128), nullable=True)
    remote_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    uuid: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[PanelAccountStatus] = mapped_column(
        Enum(PanelAccountStatus, name="panel_account_status", native_enum=False),
        default=PanelAccountStatus.pending,
    )
    links: Mapped[list] = mapped_column(JSONType, default=list)
    # Optional: astra group_id (str) → share links belonging to that group on this panel.
    # Used when several groups share one panel (PasarGuard remote_group_ids / Marzban protocols).
    links_by_group: Mapped[dict | None] = mapped_column(JSONType, nullable=True, default=dict)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Accumulated raw bytes on Astra (sum of positive remote deltas; survives remote resets).
    used_traffic: Mapped[int] = mapped_column(BigInteger, default=0)
    # Last observed remote counter (high-water / reset detection). NULL = not primed.
    # On first schema sync we backfill last_remote_raw = used_traffic so existing
    # meters do not double-count when the delta pipeline starts.
    reset_confirmed_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    last_remote_raw: Mapped[int | None] = mapped_column(BigInteger, nullable=True, default=None)
    # Coefficient periods: past usage stays at old rate; only delta uses current coeff.
    # weighted = coeff_anchor_weighted + (raw - coeff_anchor_raw) * applied_coefficient
    coeff_anchor_raw: Mapped[int] = mapped_column(BigInteger, default=0)
    coeff_anchor_weighted: Mapped[int] = mapped_column(BigInteger, default=0)
    applied_coefficient: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    user = relationship("User", back_populates="panel_accounts")
    panel = relationship("Panel", back_populates="accounts")
