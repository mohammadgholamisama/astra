import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  CheckCircle2,
  Cloud,
  Loader2,
  Network,
  RefreshCw,
  Server,
  ShieldAlert,
  ShieldCheck,
  XCircle,
} from "lucide-react";
import { ApiError, api } from "../lib/api";
import { toFaDigits } from "../lib/format";

type Edge = {
  id: number;
  name: string;
  ip: string;
  priority: number;
  health_ports: number[];
  enabled: boolean;
  healthy: boolean | null;
  last_latency_ms: number | null;
  consecutive_ok: number;
  consecutive_fail: number;
  last_error: string;
  last_check_at: string | null;
  note: string;
  is_active: boolean;
};

type Settings = {
  token_set: boolean;
  token_masked: string;
  root_domain: string;
  subdomain: string;
  zone_id: string;
  record_id: string;
  proxied: boolean;
  auto_failover: boolean;
  active_edge_id: number | null;
  active_ip: string;
  last_error: string;
  last_ok: boolean | null;
  last_check_at: string | null;
  last_sync_at: string | null;
  check_interval_sec: number;
};

type LogRow = {
  id: number;
  level: string;
  event: string;
  message: string;
  from_ip: string;
  to_ip: string;
  created_at: string | null;
};

type Snap = {
  ok?: boolean;
  message?: string;
  settings: Settings;
  edges: Edge[];
  logs: LogRow[];
};

function statusTone(e: Edge): "ok" | "bad" | "mute" | "warn" {
  if (!e.enabled) return "warn";
  if (e.healthy === true) return "ok";
  if (e.healthy === false) return "bad";
  return "mute";
}

export default function ClusterPage() {
  const qc = useQueryClient();
  const [tokenDraft, setTokenDraft] = useState("");
  const [flash, setFlash] = useState<{ ok: boolean; text: string } | null>(null);

  const { data, isLoading, isFetching, error, refetch } = useQuery({
    queryKey: ["tunnel-cluster"],
    queryFn: () => api<Snap>("/api/admin/sub-cluster", { timeoutMs: 30_000 }),
    refetchInterval: 15_000,
  });

  const syncMut = useMutation({
    mutationFn: () =>
      api<Snap>("/api/admin/sub-cluster/sync", {
        method: "POST",
        timeoutMs: 90_000,
      }),
    onSuccess: (res) => {
      qc.setQueryData(["tunnel-cluster"], res);
      setFlash({
        ok: res.ok !== false && !res.settings?.last_error,
        text: res.message || "همگام‌سازی انجام شد",
      });
    },
    onError: (e) =>
      setFlash({
        ok: false,
        text: e instanceof ApiError ? e.message : "Sync ناموفق",
      }),
  });

  const saveTokenMut = useMutation({
    mutationFn: () =>
      api<Snap>("/api/admin/sub-cluster/settings", {
        method: "POST",
        body: JSON.stringify({ api_token: tokenDraft }),
      }),
    onSuccess: (res) => {
      qc.setQueryData(["tunnel-cluster"], res);
      setTokenDraft("");
      setFlash({ ok: true, text: "توکن ذخیره شد" });
    },
    onError: (e) =>
      setFlash({
        ok: false,
        text: e instanceof ApiError ? e.message : "ذخیره توکن ناموفق",
      }),
  });

  const toggleMut = useMutation({
    mutationFn: (patch: Record<string, unknown>) =>
      api<Snap>("/api/admin/sub-cluster/settings", {
        method: "POST",
        body: JSON.stringify(patch),
      }),
    onSuccess: (res) => {
      qc.setQueryData(["tunnel-cluster"], res);
      setFlash({ ok: true, text: "تنظیمات ذخیره شد" });
    },
  });

  const edgeToggleMut = useMutation({
    mutationFn: (edge: Edge) =>
      api<Snap>("/api/admin/sub-cluster/edges", {
        method: "POST",
        body: JSON.stringify({
          id: edge.id,
          name: edge.name,
          ip: edge.ip,
          priority: edge.priority,
          health_ports: edge.health_ports,
          enabled: !edge.enabled,
          note: edge.note,
        }),
      }),
    onSuccess: (res) => {
      qc.setQueryData(["tunnel-cluster"], res);
      void syncMut.mutate();
    },
  });

  const s = data?.settings;
  const edges = data?.edges || [];
  const logs = data?.logs || [];
  const busy = isFetching || syncMut.isPending || saveTokenMut.isPending;

  const stats = useMemo(() => {
    const healthy = edges.filter((e) => e.enabled && e.healthy).length;
    const total = edges.filter((e) => e.enabled).length;
    return [
      {
        label: "Active روی CF",
        value: s?.active_ip || "—",
        tone: s?.active_ip ? "ok" : "warn",
        icon: Cloud,
      },
      {
        label: "سالم / فعال",
        value: `${toFaDigits(healthy)}/${toFaDigits(total)}`,
        tone: healthy === total && total > 0 ? "ok" : "warn",
        icon: Server,
      },
      {
        label: "چک خودکار",
        value: s?.auto_failover === false ? "خاموش" : `${toFaDigits(s?.check_interval_sec || 30)}ث`,
        tone: s?.auto_failover === false ? "warn" : "ok",
        icon: RefreshCw,
      },
      {
        label: "پروکسی CF",
        value: s?.proxied ? "نارنجی" : "خاکستری",
        tone: "mute",
        icon: Network,
      },
    ] as const;
  }, [edges, s]);

  return (
    <div className="cluster-page admin-page">
      <header className="workers-hero">
        <div>
          <p className="workers-kicker">TUNNEL CLUSTER · DNS FAILOVER</p>
          <h1 className="page-title">کلاستر تانل ایران</h1>
          <p className="page-sub">
            فقط با Cloudflare DNS (رایگان): هر{" "}
            {toFaDigits(s?.check_interval_sec || 30)} ثانیه هم پورت و هم صفحهٔ واقعی{" "}
            <code dir="ltr">/health</code> روی{" "}
            <code dir="ltr">{s?.subdomain || "sub.vokqem.ir"}</code> چک می‌شود؛ اگر
            اپ قطع باشد DNS به سرور سالم بعدی می‌رود. خرید Load Balancing لازم نیست.
          </p>
        </div>
        <div className="workers-hero-actions">
          <button
            type="button"
            className="btn"
            disabled={busy}
            onClick={() => syncMut.mutate()}
          >
            {syncMut.isPending ? (
              <Loader2 size={16} className="spin" />
            ) : (
              <RefreshCw size={16} />
            )}
            همگام‌سازی و تست
          </button>
        </div>
      </header>

      {flash && (
        <div className={`cluster-flash ${flash.ok ? "ok" : "bad"}`}>{flash.text}</div>
      )}
      {error && (
        <div className="cluster-flash bad">
          {error instanceof ApiError ? error.message : "خطا در خواندن کلاستر"}
        </div>
      )}
      {!!s?.last_error && (
        <div className="cluster-flash bad">
          <ShieldAlert size={16} /> {s.last_error}
        </div>
      )}

      <div className="workers-stats">
        {stats.map((x) => (
          <div key={x.label} className={`workers-stat ${x.tone}`}>
            <x.icon size={20} />
            <div>
              <span>{x.label}</span>
              <strong dir="ltr">{x.value}</strong>
            </div>
          </div>
        ))}
      </div>

      {isLoading && !data ? (
        <div className="card cluster-loading">
          <Loader2 className="spin" /> در حال بارگذاری…
        </div>
      ) : (
        <div className="cluster-grid">
          {edges.map((e) => {
            const tone = statusTone(e);
            return (
              <article key={e.id} className={`cluster-card ${tone === "warn" ? "off" : tone}`}>
                <header>
                  <div>
                    <h2>
                      {e.name}{" "}
                      <span className="cluster-prio">P{toFaDigits(e.priority)}</span>
                    </h2>
                    <p>{e.note || "—"}</p>
                  </div>
                  <span className={`cluster-badge ${tone}`}>
                    {e.is_active
                      ? "Active"
                      : !e.enabled
                        ? "خاموش"
                        : e.healthy
                          ? "سالم"
                          : e.healthy === false
                            ? "قطع"
                            : "—"}
                  </span>
                </header>
                <code className="cluster-ip" dir="ltr">
                  {e.ip}
                </code>
                <div className="cluster-dns-flag">
                  پورت‌ها:{" "}
                  <span dir="ltr">
                    {(e.health_ports || [443]).join(", ")}
                  </span>
                  {" · "}
                  تأخیر:{" "}
                  {e.last_latency_ms != null
                    ? `${toFaDigits(Math.round(e.last_latency_ms))}ms`
                    : "—"}
                </div>
                <div className="cluster-checks">
                  <div className={`cluster-check ${tone}`}>
                    {e.healthy ? (
                      <CheckCircle2 size={16} />
                    ) : e.healthy === false ? (
                      <XCircle size={16} />
                    ) : (
                      <Network size={16} />
                    )}
                    <div>
                      <strong>HTTPS /health</strong>
                      <span>
                        {e.last_error ||
                          (e.healthy
                            ? `ok×${toFaDigits(e.consecutive_ok)}`
                            : e.healthy === false
                              ? `fail×${toFaDigits(e.consecutive_fail)}`
                              : "هنوز چک نشده")}
                      </span>
                    </div>
                  </div>
                </div>
                <div className="cluster-edge-actions">
                  <button
                    type="button"
                    className={`btn ${e.enabled ? "ghost" : ""}`}
                    disabled={busy || edgeToggleMut.isPending}
                    onClick={() => edgeToggleMut.mutate(e)}
                  >
                    {e.enabled ? "غیرفعال کردن" : "فعال کردن"}
                  </button>
                </div>
              </article>
            );
          })}
        </div>
      )}

      <section className="card cluster-cf">
        <header className="cluster-cf-head">
          <div>
            <h3>
              <Cloud size={18} /> تنظیمات Cloudflare DNS
            </h3>
            <p className="page-sub">
              توکن فقط با دسترسی <strong>Zone → DNS → Edit</strong>. Zone ID
              خودکار گرفته می‌شود.
            </p>
          </div>
          {s?.token_set ? (
            <span className="cluster-badge ok">توکن آماده</span>
          ) : (
            <span className="cluster-badge warn">توکن لازم</span>
          )}
        </header>

        <div className="cluster-cf-meta">
          <div>
            <span>توکن</span>
            <strong dir="ltr">{s?.token_set ? s.token_masked : "—"}</strong>
          </div>
          <div>
            <span>دامنه</span>
            <strong dir="ltr">{s?.root_domain || "—"}</strong>
          </div>
          <div>
            <span>ساب‌دامین</span>
            <strong dir="ltr">{s?.subdomain || "—"}</strong>
          </div>
          <div>
            <span>Record</span>
            <strong dir="ltr">
              {s?.record_id ? `${s.record_id.slice(0, 8)}…` : "—"}
            </strong>
          </div>
        </div>

        <div className="cluster-cf-form">
          <input
            type="password"
            dir="ltr"
            placeholder="Cloudflare API Token"
            value={tokenDraft}
            onChange={(ev) => setTokenDraft(ev.target.value)}
            autoComplete="off"
          />
          <button
            type="button"
            className="btn ghost"
            disabled={!tokenDraft.trim() || saveTokenMut.isPending}
            onClick={() => saveTokenMut.mutate()}
          >
            ذخیره توکن
          </button>
          <button
            type="button"
            className="btn ghost"
            disabled={!s || toggleMut.isPending}
            onClick={() =>
              toggleMut.mutate({ auto_failover: !(s?.auto_failover !== false) })
            }
          >
            {s?.auto_failover === false
              ? "روشن کردن Auto-Failover"
              : "خاموش کردن Auto-Failover"}
          </button>
          <button
            type="button"
            className="btn ghost"
            disabled={!s || toggleMut.isPending}
            onClick={() => toggleMut.mutate({ proxied: !s?.proxied })}
          >
            پروکسی: {s?.proxied ? "نارنجی" : "خاکستری"}
          </button>
        </div>
      </section>

      <section className="card cluster-dns">
        <h3>
          <ShieldCheck size={18} /> لاگ Failover
        </h3>
        {logs.length === 0 ? (
          <p className="page-sub">هنوز رویدادی ثبت نشده.</p>
        ) : (
          <div className="cluster-log-list">
            {logs.map((lg) => (
              <div
                key={lg.id}
                className={`cluster-log-row ${
                  lg.level === "error" ? "bad" : lg.level === "warn" ? "warn" : ""
                }`}
              >
                <span className="cluster-log-time" dir="ltr">
                  {(lg.created_at || "").replace("T", " ").slice(0, 19)}
                </span>
                <span className="cluster-log-ev">{lg.event}</span>
                <span className="cluster-log-msg">{lg.message}</span>
              </div>
            ))}
          </div>
        )}
      </section>
    </div>
  );
}
