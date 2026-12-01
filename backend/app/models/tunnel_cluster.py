"""Iran tunnel cluster — free Cloudflare DNS failover (no Load Balancing)."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.core.types import JSONType


class TunnelClusterSettings(Base):
    """Singleton row (id=1) for Cloudflare DNS failover config."""

    __tablename__ = "tunnel_cluster_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    api_token: Mapped[str] = mapped_column(Text, default="")
    root_domain: Mapped[str] = mapped_column(String(253), default="vokqem.ir")
    subdomain: Mapped[str] = mapped_column(String(253), default="sub.vokqem.ir")
    zone_id: Mapped[str] = mapped_column(String(64), default="")
    record_id: Mapped[str] = mapped_column(String(64), default="")
    proxied: Mapped[bool] = mapped_column(Boolean, default=True)
    auto_failover: Mapped[bool] = mapped_column(Boolean, default=True)
    active_edge_id: Mapped[int | None] = mapped_column(
        ForeignKey("tunnel_cluster_edges.id", ondelete="SET NULL"),
        nullable=True,
        default=None,
    )
    active_ip: Mapped[str] = mapped_column(String(64), default="")
    last_error: Mapped[str] = mapped_column(Text, default="")
    last_ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    last_check_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )
    last_sync_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class TunnelClusterEdge(Base):
    __tablename__ = "tunnel_cluster_edges"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120), default="")
    ip: Mapped[str] = mapped_column(String(64), index=True)
    # Lower number = higher priority (1 is preferred)
    priority: Mapped[int] = mapped_column(Integer, default=100, index=True)
    # e.g. [443] or [80, 443]
    health_ports: Mapped[list] = mapped_column(JSONType, default=list)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # Runtime health (updated by worker)
    healthy: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    last_latency_ms: Mapped[float | None] = mapped_column(Float, nullable=True, default=None)
    consecutive_ok: Mapped[int] = mapped_column(Integer, default=0)
    consecutive_fail: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str] = mapped_column(Text, default="")
    last_check_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )
    note: Mapped[str] = mapped_column(String(200), default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class TunnelClusterLog(Base):
    __tablename__ = "tunnel_cluster_logs"

    id: Mapped[int] = mapped_column(primary_key=True)
    level: Mapped[str] = mapped_column(String(16), default="info")  # info|warn|error
    event: Mapped[str] = mapped_column(String(64), default="")  # failover|failback|sync|error|check
    message: Mapped[str] = mapped_column(Text, default="")
    from_ip: Mapped[str] = mapped_column(String(64), default="")
    to_ip: Mapped[str] = mapped_column(String(64), default="")
    edge_id: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    meta: Mapped[dict | None] = mapped_column(JSONType, nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
