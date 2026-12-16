from pydantic import BaseModel, Field


class ConfigOrderItemIn(BaseModel):
    host: str
    port: int = Field(..., ge=1, le=65535)
    match_host: str = ""
    label: str | None = None


class ConfigOrderItemOut(BaseModel):
    host: str
    port: int
    match_host: str = ""
    label: str | None = None
    # Original remark from the upstream panel share-link (for admin UI)
    source_remark: str | None = None
    sort_order: int = 0
    in_sample: bool = True
    sample_link: str | None = None
    protocol: str | None = None
    panel_names: list[str] = Field(default_factory=list)
    group_names: list[str] = Field(default_factory=list)
    # From sales-group category folder (مستقیم / تانل / گیمینگ)
    category_name: str | None = None
    # From group.usage_cost (e.g. 5.5)
    usage_cost: float | None = None
    hidden: bool = False
    country_code: str | None = None
    flag: str | None = None
    flag_exact: bool = False
    avg_ping: float | None = None
    device_count: int | None = None


class ConfigOrderWorkspaceOut(BaseModel):
    items: list[ConfigOrderItemOut]
    sample_ready: bool = False
    total_sample_links: int = 0
    ordered_count: int = 0
    active_panel_count: int = 0
    inventory_panel_count: int = 0
    # True = ignore app ping-rank; keep admin drag order on every sub
    manual_lock: bool = False
    app_tests_enabled: bool = True


class ConfigOrderManualLockBody(BaseModel):
    enabled: bool


class ConfigOrderSaveBody(BaseModel):
    items: list[ConfigOrderItemIn]


class PingRankItemIn(BaseModel):
    """One fingerprint avg from multi-device ping hub (last 15 minutes)."""

    host: str
    port: int = Field(..., ge=1, le=65535)
    match_host: str = ""
    label: str | None = None
    avg_ping: float = -1
    download_kbps: float = 0
    upload_kbps: float = 0
    packet_loss_pct: float = -1
    has_packet_loss: bool = False
    jitter_ms: float = -1
    stability_pct: float = -1
    uptime_pct: float = -1
    sample_count: int = 0
    device_count: int = 0
    # Legacy field — ignored by apply_ping_rank (tests never auto-hide)
    fail_device_count: int = 0
    # Optional per-operator samples from ping-hub (for panel analytics)
    operator_pings: list[dict] | None = None


class PingRankBody(BaseModel):
    items: list[PingRankItemIn]
