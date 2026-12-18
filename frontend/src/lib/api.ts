const API_BASE = import.meta.env.VITE_API_BASE || "";

export class ApiError extends Error {
  status: number;
  code?: string;
  retryAfter?: number;
  constructor(
    status: number,
    message: string,
    code?: string,
    retryAfter?: number
  ) {
    super(message);
    this.status = status;
    this.code = code;
    this.retryAfter = retryAfter;
  }
}

function authHeaders(): HeadersInit {
  const token = localStorage.getItem("astra_token");
  return token ? { Authorization: `Bearer ${token}` } : {};
}

/** Parse FastAPI `detail` (string | object | validation array). */
function parseApiDetail(body: unknown): {
  message: string;
  code?: string;
  retryAfter?: number;
} {
  if (!body || typeof body !== "object") {
    return { message: "خطای ناشناخته" };
  }
  const detail = (body as { detail?: unknown }).detail;
  if (typeof detail === "string") {
    return { message: detail };
  }
  if (Array.isArray(detail)) {
    const parts = detail.map((item) => {
      if (item && typeof item === "object" && "msg" in item) {
        return String((item as { msg: unknown }).msg);
      }
      return String(item);
    });
    return { message: parts.filter(Boolean).join("؛ ") || "داده نامعتبر است" };
  }
  if (detail && typeof detail === "object") {
    const d = detail as {
      message?: unknown;
      msg?: unknown;
      code?: unknown;
      retry_after?: unknown;
    };
    const message = String(d.message || d.msg || "خطای درخواست");
    const code = d.code != null ? String(d.code) : undefined;
    let retryAfter: number | undefined;
    const ra = Number(d.retry_after);
    if (Number.isFinite(ra) && ra > 0) retryAfter = Math.floor(ra);
    return { message, code, retryAfter };
  }
  return { message: "خطای درخواست" };
}

type ApiOptions = RequestInit & { timeoutMs?: number };

export async function api<T>(
  path: string,
  options: ApiOptions = {}
): Promise<T> {
  const { timeoutMs, ...fetchInit } = options;
  const headers: HeadersInit = {
    ...(fetchInit.body instanceof FormData ? {} : { "Content-Type": "application/json" }),
    ...authHeaders(),
    ...(fetchInit.headers || {}),
  };

  const controller =
    typeof timeoutMs === "number" && timeoutMs > 0 ? new AbortController() : null;
  const timer = controller
    ? window.setTimeout(() => controller.abort(), timeoutMs)
    : null;
  let res: Response;
  try {
    res = await fetch(`${API_BASE}${path}`, {
      ...fetchInit,
      headers,
      signal: controller?.signal ?? fetchInit.signal,
    });
  } catch (e) {
    if (timer != null) window.clearTimeout(timer);
    const aborted =
      (e instanceof DOMException && e.name === "AbortError") ||
      (e instanceof Error && e.name === "AbortError");
    if (aborted) {
      throw new ApiError(504, "پاسخ از سرور نرسید (تایم‌اوت) — دوباره تلاش کنید");
    }
    throw e;
  }
  if (timer != null) window.clearTimeout(timer);
  if (!res.ok) {
    let message = res.statusText || "خطای درخواست";
    let code: string | undefined;
    let retryAfter: number | undefined;
    try {
      const j = await res.json();
      const parsed = parseApiDetail(j);
      message = parsed.message;
      code = parsed.code;
      retryAfter = parsed.retryAfter;
    } catch {
      if (res.status === 502 || res.status === 504) {
        message = "پاسخ از سرور نرسید (تایم‌اوت) — دوباره تلاش کنید";
      } else if (res.status === 503) {
        message = "سرور موقتاً شلوغ است — چند ثانیه بعد دوباره تلاش کنید";
      } else if (res.status >= 500) {
        message =
          "عملیات روی سرور کامل نشد — دوباره تلاش کنید (اگر تکرار شد، لاگ astra را ببینید)";
      } else if (!message || message === "Error") {
        message = "خطای درخواست";
      }
    }
    // Session expired — force re-login (avoid confusing remote-panel auth errors)
    if (res.status === 401 && !path.includes("/api/admin/token")) {
      localStorage.removeItem("astra_token");
      if (typeof window !== "undefined" && !window.location.pathname.startsWith("/login")) {
        window.location.assign("/login");
      }
    }
    throw new ApiError(res.status, message, code, retryAfter);
  }
  if (res.status === 204) return undefined as T;
  return res.json();
}

export async function login(username: string, password: string) {
  const body = new URLSearchParams();
  body.set("username", username);
  body.set("password", password);
  const res = await fetch(`${API_BASE}/api/admin/token`, {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body,
  });
  if (!res.ok) {
    let message = "نام کاربری یا رمز عبور اشتباه است";
    let code: string | undefined;
    let retryAfter: number | undefined;
    try {
      const j = await res.json();
      const parsed = parseApiDetail(j);
      if (parsed.message) message = parsed.message;
      code = parsed.code;
      retryAfter = parsed.retryAfter;
    } catch {
      /* ignore */
    }
    const hdr = Number(res.headers.get("Retry-After") || 0);
    if (!retryAfter && Number.isFinite(hdr) && hdr > 0) {
      retryAfter = Math.floor(hdr);
    }
    if (res.status === 429) {
      message =
        message ||
        "ورود موقتاً قفل شده — چند دقیقه دیگر دوباره تلاش کنید";
      code = code || "LOGIN_LOCKED";
    }
    throw new ApiError(res.status, message, code, retryAfter);
  }
  return res.json() as Promise<{ access_token: string; token_type: string }>;
}

export type PanelType = "sanaei" | "pasarguard" | "marzban" | "rebecca" | "guard" | "astra";

export interface AstraOutbound {
  id: number;
  panel_id: number;
  uri: string;
  uri_hash?: string;
  remark: string;
  protocol: string;
  host: string;
  port: number;
  is_enabled: boolean;
  last_ping_ms: number | null;
  last_ping_ok: boolean | null;
  last_ping_at: string | null;
  sort_order: number;
  created_at?: string | null;
}

/** Upstream subscription bound as the outbound source for an Astra panel. */
export interface AstraOutboundSubscription {
  url: string;
  title: string | null;
  upload: number;
  download: number;
  total: number;
  expire: number;
  synced_at: string | null;
  error: string | null;
  count: number;
  selected_hash?: string | null;
}

/** One pickable share-link inside a subscription preview. */
export interface AstraOutboundSubConfig {
  index: number;
  uri: string;
  uri_hash: string;
  remark: string;
  protocol: string;
  host: string;
  port: number;
  used: boolean;
  used_by_panel_id: number | null;
  used_by_panel_name: string | null;
}

export interface AstraOutboundSubPreview {
  url: string;
  title: string | null;
  upload: number;
  download: number;
  total: number;
  expire: number;
  count: number;
  configs: AstraOutboundSubConfig[];
}

export interface AstraNodeClient {
  id: number;
  panel_id: number;
  email: string;
  uuid: string;
  enable: boolean;
  data_limit: number;
  used_traffic: number;
  weighted_used: number;
  coefficient: number;
  limit_ip: number;
  expire: number;
  on_hold_expire_duration?: number;
  links_count: number;
  share_links?: string[];
  subscription_url?: string | null;
  user_id: number | null;
  astra_username: string | null;
  user_status: string | null;
  group_id: number | null;
  group_name: string | null;
  account_status: string | null;
  account_used_traffic: number | null;
  created_at?: string | null;
}

export interface Panel {
  id: number;
  name: string;
  type: PanelType;
  base_url: string;
  username: string | null;
  has_password: boolean;
  has_token: boolean;
  meta: Record<string, unknown>;
  is_active: boolean;
  /** null = default bucket «همه پنل‌ها» (UI only) */
  category_id?: number | null;
  /** Admin UI order on Panels page (drag-reorder) */
  sort_order?: number;
  /** Assigned remote worker (ops routed when online) */
  worker_id?: number | null;
  last_ok_at: string | null;
  created_at: string;
}

export interface PanelCategory {
  id: number;
  name: string;
  sort_order: number;
  panels_count: number;
  created_at: string;
}

export interface GroupPanel {
  panel_id: number;
  config: Record<string, unknown>;
  priority: number;
  panel_name?: string | null;
  panel_type?: string | null;
  panel_is_active?: boolean;
}

export interface Group {
  id: number;
  name: string;
  description: string | null;
  is_disabled: boolean;
  /** Optional text in real config remarks for this group's panels: `#1. TAG 2.5G | name` */
  config_tag?: string;
  /** Admin cost unit for this group's traffic (e.g. 7) — for later billing/organize */
  usage_cost?: number | null;
  /** Sub layout bucket set by admin: direct | tunnel | gaming | other */
  order_kind?: "direct" | "tunnel" | "gaming" | "other" | string;
  /** Optional info messages prepended as first configs in subscription */
  notices?: string[];
  /** null = default bucket «همه گروه‌ها» */
  category_id?: number | null;
  /** Admin UI order on Groups page (drag-reorder) */
  sort_order?: number;
  panels: GroupPanel[];
  created_at: string;
}

export interface GroupCategory {
  id: number;
  name: string;
  sort_order: number;
  groups_count: number;
  created_at: string;
}

export interface PanelAccount {
  id: number;
  panel_id: number;
  /** Astra sales group this remote account belongs to (per-group coeffs). */
  group_id?: number | null;
  panel_name?: string | null;
  panel_type?: string | null;
  panel_base_url?: string | null;
  panel_is_active?: boolean;
  remote_username: string | null;
  status: string;
  links: string[];
  error_message: string | null;
  used_traffic: number;
  /** Bytes already locked before the current coefficient period */
  coeff_anchor_raw?: number;
  coeff_anchor_weighted?: number;
  applied_coefficient?: number | null;
  last_sync_at: string | null;
  /** When this panel account / config was first created in Astra */
  created_at?: string | null;
  configs_count?: number;
  /** List API omits link URLs — true when remote has real vless/ss/… shares. */
  has_share_link?: boolean;
}

export interface User {
  username: string;
  display_name?: string | null;
  status: string;
  used_traffic: number;
  lifetime_used_traffic: number;
  data_limit: number;
  expire: number | null;
  on_hold_expire_duration?: number;
  /** When false, subscription omits settings «تبلیغ اول» */
  include_promo_first?: boolean;
  /** When true: curated 100 first, then every remaining config in the sub */
  full_subscription?: boolean;
  note: string | null;
  subscription_url: string;
  links: string[];
  group_ids: number[];
  /** Bound sales category — auto-syncs when category groups change */
  source_category_id?: number | null;
  panel_accounts: PanelAccount[];
  created_at?: string;
  activated_at?: string | null;
  limited_at?: string | null;
}

export interface FullSubscriptionResult {
  username: string;
  full_subscription: boolean;
  user?: User | null;
}

/** Bot/panel: turn full subscription on/off for one user. */
export async function setUserFullSubscription(
  username: string,
  enabled: boolean
): Promise<FullSubscriptionResult> {
  return api<FullSubscriptionResult>(
    `/api/user/${encodeURIComponent(username)}/full-subscription`,
    {
      method: "PUT",
      body: JSON.stringify({ enabled }),
      timeoutMs: 15_000,
    }
  );
}

/** Bot/panel: read full-subscription flag. */
export async function getUserFullSubscription(
  username: string
): Promise<FullSubscriptionResult> {
  return api<FullSubscriptionResult>(
    `/api/user/${encodeURIComponent(username)}/full-subscription`,
    { timeoutMs: 12_000 }
  );
}

export interface UserResetPanelResult {
  panel_id: number;
  panel_name: string;
  ok: boolean;
  error: string | null;
}

export interface UserResetResponse {
  user: User;
  panels: UserResetPanelResult[];
  ok_count: number;
  fail_count: number;
  message: string;
}

export interface TopUserStat {
  username: string;
  display_name: string | null;
  used_traffic: number;
  raw_used_traffic?: number;
  data_limit: number;
  status: string;
  expire: number;
}

export interface OpsPhase {
  id: string;
  label: string;
  status: "pending" | "running" | "done" | "skipped" | "error" | string;
  done: number;
  total: number;
  ok: number;
  failed: number;
}

export interface OpsJob {
  id: string;
  active: boolean;
  kind?: string | null;
  kind_label?: string;
  icon?: string;
  title?: string;
  message?: string;
  group_id?: number | null;
  group_name?: string;
  phase?: string | null;
  phases?: OpsPhase[];
  done?: number;
  total?: number;
  ok?: number;
  failed?: number;
  users_total?: number;
  /** Short failure lines (username / phase / reason) when wave had errors */
  errors?: string[];
  started_at?: number | null;
  updated_at?: number | null;
  finished_at?: number | null;
}

export interface BackgroundOps {
  active: boolean;
  count_active?: number;
  jobs?: OpsJob[];
  // legacy primary-job fields (still filled by API)
  kind?: string | null;
  title?: string;
  group_id?: number | null;
  group_name?: string;
  phase?: string | null;
  phases?: OpsPhase[];
  users_total?: number;
  started_at?: number | null;
  updated_at?: number | null;
  finished_at?: number | null;
  message?: string;
  ok?: number;
  failed?: number;
}

export interface SystemStats {
  version: string;
  panel: string;
  users_total: number;
  users_active: number;
  users_expired?: number;
  users_limited?: number;
  users_on_hold?: number;
  users_with_errors?: number;
  panels_total: number;
  panels_active: number;
  groups_total: number;
  group_categories_total: number;
  sync_errors: number;
  total_used_traffic: number;
  total_used_traffic_raw?: number;
  top_users?: TopUserStat[];
  update_supported?: boolean;
  background_ops?: BackgroundOps;
}

export interface HostBytesStat {
  total: number;
  used: number;
  free: number;
  percent: number;
  available?: number;
}

export interface HostDiskStat extends HostBytesStat {
  mount: string;
}

export interface HostServiceStat {
  name: string;
  label: string;
  state: string;
}

export interface HostMetrics {
  ok: boolean;
  engine: string;
  hostname: string;
  os: string;
  arch: string;
  python: string;
  collected_at: number;
  cpu_percent: number;
  cpu_count_logical: number;
  cpu_count_physical?: number | null;
  cpu_per_core: number[];
  cpu_freq_mhz?: number | null;
  load_avg: [number, number, number] | number[];
  memory: HostBytesStat;
  swap: HostBytesStat;
  disks: HostDiskStat[];
  uptime_seconds: number;
  boot_time: number;
  process_count: number;
  net: {
    bytes_sent: number;
    bytes_recv: number;
    packets_sent: number;
    packets_recv: number;
  };
  services: HostServiceStat[];
  note?: string;
}

export interface UpdateStatus {
  available: boolean;
  check_ok?: boolean;
  update_available: boolean;
  local_version: string;
  remote_version: string;
  git_behind?: boolean;
  message: string;
}

export interface ApiKey {
  id: number;
  name: string;
  key_prefix: string;
  note: string | null;
  is_active: boolean;
  expires_at: string | null;
  created_at: string;
  allowed_routes?: string[] | null;
  scope_count?: number;
  scope_mode?: "custom" | "defaults" | "inherit_docs" | "empty";
  key?: string;
}

export function formatBytes(n: number): string {
  if (!n) return "∞";
  const u = ["B", "KB", "MB", "GB", "TB"];
  let x = n;
  for (const unit of u) {
    if (x < 1024) return `${x.toFixed(1)} ${unit}`;
    x /= 1024;
  }
  return `${x.toFixed(1)} PB`;
}

export function gbToBytes(gb: number): number {
  return Math.round(gb * 1024 ** 3);
}

export function bytesToGbInput(bytes: number | null | undefined): string {
  const n = Number(bytes) || 0;
  if (n <= 0) return "0";
  const gb = n / 1024 ** 3;
  if (gb >= 100) return String(Math.round(gb));
  const rounded = Math.round(gb * 1000) / 1000;
  return String(rounded);
}

/** Remaining whole days until expire; 0 if unlimited or already expired. */
export function expireToDaysInput(expire: number | null | undefined): string {
  const ts = Number(expire) || 0;
  if (ts <= 0) return "0";
  const now = Math.floor(Date.now() / 1000);
  if (ts <= now) return "0";
  return String(Math.ceil((ts - now) / 86400));
}
