import { Fragment, useEffect, useMemo, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  ArrowDown,
  ArrowUp,
  ChevronDown,
  ChevronUp,
  Eye,
  EyeOff,
  Globe2,
  GripVertical,
  Loader2,
  Radar,
  RefreshCw,
  Save,
  Search,
  ListOrdered,
  X,
} from "lucide-react";
import { ToastStack, useToastStack } from "../components/ToastStack";
import { ApiError, api } from "../lib/api";
import { countriesForPicker, countryName } from "../lib/countries";
import { toFaDigits } from "../lib/format";

type QualityWindow = {
  start: number;
  end: number;
  samples: number;
  responsive: number;
  device_count: number;
  run_count: number;
  pages: number;
  devices: Array<{
    id: string;
    last_seen: number;
    samples: number;
    responsive: number;
    run_count: number;
    network_details: Array<{ name: string; source: string; samples: number; responsive: number; last_seen?: number }>;
    latest_run: {
      selected: number;
      eligible: number;
      measured: number;
      received: number;
      samples: number;
      responsive: number;
    } | null;
  }>;
};

function QualityStats() {
  const [page, setPage] = useState(1);
  const [expanded, setExpanded] = useState<string | null>(null);
  const { data, isError } = useQuery({
    queryKey: ["v2plus-quality", page],
    queryFn: () => api<QualityWindow>(`/api/admin/config-order/quality?page=${page}`),
    refetchInterval: 10000,
  });
  const time = (seconds: number) => new Date(seconds * 1000).toLocaleTimeString("fa-IR");
  const number = (value: number) => value.toLocaleString("fa-IR");
  return (
    <section className="admin-card quality-stats" aria-label="تست‌های دریافتی v2Plus">
      <header className="quality-heading">
        <h2>تست‌های دریافتی v2Plus</h2>
        <span>۶۰ دقیقهٔ اخیر</span>
      </header>
      {isError ? <p role="status">دریافت آمار ناموفق بود.</p> : !data ? <p>در حال دریافت آمار…</p> : <>
        <dl>
          <div><dt>دستگاه</dt><dd>{number(data.device_count)}</dd></div>
          <div><dt>تست گروهی</dt><dd>{number(data.run_count)}</dd></div>
          <div><dt>نتیجهٔ ثبت‌شده</dt><dd>{number(data.samples)}</dd></div>
        </dl>
        {data.device_count === 0 && <p>در این بازه گزارشی دریافت نشده.</p>}
        {data.devices.length > 0 && <div className="quality-table-scroll">
          <table className="quality-table">
            <thead><tr><th>دستگاه</th><th>تست گروهی</th><th>پاسخ‌دار</th><th>بی‌پاسخ</th><th>آخرین دریافت</th></tr></thead>
            <tbody>{data.devices.map(device => {
              const open = expanded === device.id;
              const test = device.latest_run;
              const sources: Record<string, string> = {
                asn: "شبکهٔ IP گزارش (ASN)", legacy: "ثبت قدیمی · تأییدنشده", unknown: "نامشخص",
              };
              return <Fragment key={device.id}>
                <tr>
                  <th scope="row"><button type="button" className="quality-device-toggle"
                    aria-expanded={open} aria-controls={open ? `quality-device-${device.id}` : undefined}
                    onClick={() => setExpanded(open ? null : device.id)}>
                    <bdi>{device.id.slice(0, 12)}</bdi>
                    {open ? <ChevronUp size={16} /> : <ChevronDown size={16} />}
                  </button></th>
                  <td>{number(device.run_count)}</td>
                  <td>{number(device.responsive)}</td>
                  <td>{number(device.samples - device.responsive)}</td>
                  <td>{time(device.last_seen)}</td>
                </tr>
                {open && <tr id={`quality-device-${device.id}`}><td colSpan={5} className="quality-device-body">
                  <table className="quality-table" aria-label="نتایج به تفکیک اینترنت">
                    <thead><tr><th>اپراتور</th><th>منبع تشخیص</th><th>نتیجه</th><th>پاسخ‌دار</th><th>آخرین دریافت</th></tr></thead>
                    <tbody>{device.network_details.map(row => <tr key={`${row.name}-${row.source}`}>
                      <th scope="row">{row.source === "legacy" ? "تأییدنشده" : row.name}</th>
                      <td title={row.source === "legacy" ? row.name : undefined}>{sources[row.source]}</td>
                      <td>{number(row.samples)}</td><td>{number(row.responsive)}</td>
                      <td>{row.last_seen != null ? <time dateTime={new Date(row.last_seen * 1000).toISOString()}>
                        {time(row.last_seen)}
                      </time> : "—"}</td>
                    </tr>)}</tbody>
                  </table>
                  {test && <p>آخرین تست گروهی · {time(test.received)} · {number(test.samples)} از {number(test.measured)} نتیجه ثبت شد</p>}
                </td></tr>}
              </Fragment>;
            })}</tbody>
          </table>
        </div>}
        {(page > 1 || data.pages > 1) && <nav className="quality-pager" aria-label="صفحات دستگاه‌ها">
          <button type="button" className="btn" disabled={page === 1} onClick={() => setPage(page - 1)}>قبلی</button>
          <span>{number(page)} از {number(data.pages)}</span>
          <button type="button" className="btn" disabled={page >= data.pages} onClick={() => setPage(page + 1)}>بعدی</button>
        </nav>}
      </>}
    </section>
  );
}

type OrderItem = {
  host: string;
  port: number;
  match_host: string;
  label: string | null;
  /** Original remark from upstream panel share-link */
  source_remark?: string | null;
  sort_order: number;
  in_sample: boolean;
  sample_link: string | null;
  protocol: string | null;
  panel_names: string[];
  group_names: string[];
  hidden: boolean;
  country_code: string | null;
  flag: string | null;
  flag_exact: boolean;
  avg_ping?: number | null;
  device_count?: number | null;
};

type Workspace = {
  items: OrderItem[];
  sample_ready: boolean;
  total_sample_links: number;
  active_panel_count?: number;
  inventory_panel_count?: number;
  ordered_count: number;
  /** ON = ignore app tests; keep admin drag order on every sub */
  manual_lock?: boolean;
  app_tests_enabled?: boolean;
};

type SamplePanelRow = {
  panel_id: number;
  panel_name: string;
  ok: boolean;
  links_count: number;
  accounts: number;
  pending?: number;
  error?: string | null;
};

type SampleReport = {
  ok_count: number;
  fail_count: number;
  panels_count: number;
  targets_count: number;
  groups_count?: number;
  links_count: number;
  gaps_left?: number;
  wiped?: boolean;
  elapsed_ms?: number;
  panels: SamplePanelRow[];
};

function flagEmoji(code: string): string {
  const c = (code || "").trim().toUpperCase();
  if (c.length !== 2) return "";
  return String.fromCodePoint(
    ...[...c].map((ch) => 0x1f1e6 + ch.charCodeAt(0) - 65)
  );
}

/** Real flag image (Windows often shows FR/DE letters for emoji flags). */
function FlagImg({
  code,
  size = 28,
  className,
}: {
  code: string;
  size?: number;
  className?: string;
}) {
  const c = (code || "").trim().toLowerCase();
  if (c.length !== 2) return null;
  const h = Math.round((size * 3) / 4);
  return (
    <img
      className={className || "config-order-flag-img"}
      src={`https://flagcdn.com/w80/${c}.png`}
      srcSet={`https://flagcdn.com/w40/${c}.png 1x, https://flagcdn.com/w80/${c}.png 2x`}
      alt=""
      width={size}
      height={h}
      loading="lazy"
      decoding="async"
      draggable={false}
    />
  );
}

function itemKey(it: Pick<OrderItem, "host" | "port" | "match_host">): string {
  return `${it.host}|${it.port}|${it.match_host || ""}`;
}

const AUTO_FLAG_KEY = "astra.config-order.auto-flag-probe";

type ProbeOut = {
  ok: boolean;
  updated: number;
  resolved: number;
  failed: number;
  total: number;
  results: Array<{
    host: string;
    port: number;
    match_host: string;
    country_code: string | null;
    flag: string | null;
    source: string;
    ok: boolean;
    detail: string | null;
  }>;
};

function endpointLabel(it: Pick<OrderItem, "host" | "port" | "match_host">): string {
  const base = `${it.host}:${it.port}`;
  return it.match_host ? `${base} · ${it.match_host}` : base;
}

function patchItem(
  list: OrderItem[],
  key: string,
  patch: Partial<OrderItem>
): OrderItem[] {
  return list.map((it) => (itemKey(it) === key ? { ...it, ...patch } : it));
}

export default function ConfigOrderPage() {
  const qc = useQueryClient();
  const { toasts, push: pushToast, dismiss: dismissToast } = useToastStack();
  const [items, setItems] = useState<OrderItem[]>([]);
  const [dirty, setDirty] = useState(false);
  const [q, setQ] = useState("");
  const [filter, setFilter] = useState<"all" | "visible" | "hidden">("all");
  const [flagRow, setFlagRow] = useState<OrderItem | null>(null);
  const [flagQ, setFlagQ] = useState("");
  const [pendingKey, setPendingKey] = useState<string | null>(null);
  const [autoFlag, setAutoFlag] = useState(() => {
    try {
      return localStorage.getItem(AUTO_FLAG_KEY) === "1";
    } catch {
      return false;
    }
  });
  const [wantProbe, setWantProbe] = useState(false);
  const [sampleReport, setSampleReport] = useState<SampleReport | null>(null);
  const flagPopRef = useRef<HTMLDivElement | null>(null);
  const dragIndex = useRef<number | null>(null);
  const autoBooted = useRef(false);
  const [overIndex, setOverIndex] = useState<number | null>(null);

  const { data, isLoading, error } = useQuery({
    queryKey: ["config-order"],
    queryFn: () => api<Workspace>("/api/admin/config-order"),
  });

  useEffect(() => {
    if (!data || dirty) return;
    setItems(data.items || []);
  }, [data, dirty]);

  useEffect(() => {
    if (!flagRow) return;
    setFlagQ("");
    function onDoc(e: MouseEvent) {
      const el = flagPopRef.current;
      if (el && !el.contains(e.target as Node)) setFlagRow(null);
    }
    function onKey(e: KeyboardEvent) {
      if (e.key === "Escape") setFlagRow(null);
    }
    document.addEventListener("mousedown", onDoc);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDoc);
      document.removeEventListener("keydown", onKey);
    };
  }, [flagRow]);

  const flagChoices = useMemo(() => countriesForPicker(flagQ), [flagQ]);

  const sampleReady = !!data?.sample_ready;
  const totalSample = data?.total_sample_links ?? 0;

  const manualLock = !!data?.manual_lock;
  const appTests = data?.app_tests_enabled ?? true;
  const setAppTests = useMutation({
    mutationFn: (enabled: boolean) => api<{ enabled: boolean }>("/api/admin/config-order/app-tests", {
      method: "PUT", body: JSON.stringify({ enabled }),
    }),
    onSuccess: ({ enabled }) => qc.setQueryData<Workspace>(["config-order"], current =>
      current ? { ...current, app_tests_enabled: enabled } : current
    ),
    onError: (error) => pushToast("err", error instanceof Error ? error.message : "ذخیرهٔ تنظیم ناموفق بود"),
  });

  const save = useMutation({
    mutationFn: (next: OrderItem[]) =>
      api<Workspace>("/api/admin/config-order", {
        method: "PUT",
        body: JSON.stringify({
          items: next.map((it) => ({
            host: it.host,
            port: it.port,
            match_host: it.match_host || "",
            label: it.label || null,
          })),
        }),
      }),
    onSuccess: (ws) => {
      setItems(ws.items || []);
      setDirty(false);
      qc.setQueryData(["config-order"], ws);
      pushToast("ok", "ترتیب ذخیره شد و روی همه ساب‌ها اعمال شد");
    },
    onError: (e) => {
      setDirty(true);
      pushToast(
        "err",
        e instanceof ApiError ? e.message : "ذخیره ترتیب ناموفق بود"
      );
    },
  });

  const setManualLock = useMutation({
    mutationFn: (enabled: boolean) =>
      api<Workspace>("/api/admin/config-order/manual-lock", {
        method: "PUT",
        body: JSON.stringify({ enabled }),
      }),
    onSuccess: (ws, enabled) => {
      qc.setQueryData(["config-order"], ws);
      if (ws?.items) setItems(ws.items);
      pushToast(
        "ok",
        enabled
          ? "ترتیب دستی روشن شد — اپ دیگر ترتیب ساب را عوض نمی‌کند"
          : "ترتیب خودکار روشن شد — ۶۰ مستقیم / ۱۸ تانل / ۲ گیمینگ + چرخش ۲۰تای آخر"
      );
    },
    onError: (e) => {
      pushToast(
        "err",
        e instanceof ApiError ? e.message : "تغییر حالت ترتیب ناموفق بود"
      );
    },
  });

  const buildSamples = useMutation({
    mutationFn: () =>
      api<{
        ok: boolean;
        workspace: Workspace;
        sample?: Partial<SampleReport> & {
          panels?: SamplePanelRow[];
        };
      }>("/api/admin/config-order/sample", {
        method: "POST",
        // Backend budgets ~250s; nginx /api allows 300s.
        timeoutMs: 280_000,
      }),
    onSuccess: (res) => {
      const ws = res.workspace;
      if (ws) {
        setItems(ws.items || []);
        setDirty(false);
        qc.setQueryData(["config-order"], ws);
      } else {
        void qc.invalidateQueries({ queryKey: ["config-order"] });
      }
      const s = res.sample;
      const okN = s?.ok_count ?? 0;
      const failN = s?.fail_count ?? 0;
      const linkN =
        s?.links_count ?? ws?.total_sample_links ?? ws?.items?.length ?? 0;
      const gN = s?.groups_count;
      const tN = s?.targets_count;
      const gaps = s?.gaps_left ?? 0;
      const panels = Array.isArray(s?.panels) ? s.panels : [];
      const wiped = !!s?.wiped;
      setSampleReport({
        ok_count: okN,
        fail_count: failN,
        panels_count: s?.panels_count ?? panels.length,
        targets_count: tN ?? 0,
        groups_count: gN,
        links_count: linkN,
        gaps_left: gaps,
        wiped,
        elapsed_ms: s?.elapsed_ms,
        panels,
      });
      const mode = wiped ? "ساخت از صفر" : "تکمیل سریع";
      const base =
        failN > 0
          ? `${mode}: ${toFaDigits(okN)} پنل موفق، ${toFaDigits(failN)} ناموفق — ${toFaDigits(linkN)} اندپوینت یکتا`
          : `${mode}: ${toFaDigits(okN)} پنل${
              gN != null ? ` / ${toFaDigits(gN)} گروه` : ""
            }${tN != null ? ` / ${toFaDigits(tN)} هدف` : ""} — ${toFaDigits(linkN)} اندپوینت یکتا`;
      const gapNote =
        gaps > 0 ? ` — ${toFaDigits(gaps)} اکانت هنوز در حال تکمیل` : "";
      const msNote =
        s?.elapsed_ms != null
          ? ` (${toFaDigits(Math.round(s.elapsed_ms / 1000))}ث)`
          : "";
      pushToast(
        failN > 0 && okN === 0 ? "err" : failN > 0 ? "err" : "ok",
        `${base}${gapNote}${msNote}`
      );
      if (autoFlag && (ws?.items?.length || 0) > 0) {
        setWantProbe(true);
      }
    },
    onError: (e) => {
      pushToast(
        "err",
        e instanceof ApiError ? e.message : "ساخت نمونه ناموفق بود"
      );
    },
  });

  const toggleHide = useMutation({
    mutationFn: async (row: OrderItem) => {
      const key = itemKey(row);
      setPendingKey(key);
      const nextHidden = !row.hidden;
      await api("/api/admin/config-visibility", {
        method: "PUT",
        body: JSON.stringify({
          host: row.host,
          port: Number(row.port),
          match_host: (row.match_host || "").trim(),
          hidden: nextHidden,
        }),
      });
      return { key, hidden: nextHidden, row };
    },
    onSuccess: ({ key, hidden, row }) => {
      setItems((prev) => patchItem(prev, key, { hidden }));
      qc.setQueryData<Workspace>(["config-order"], (old) =>
        old
          ? { ...old, items: patchItem(old.items || [], key, { hidden }) }
          : old
      );
      const ep = endpointLabel(row);
      pushToast(
        "ok",
        hidden
          ? `${ep} از همه ساب‌ها مخفی شد`
          : `${ep} دوباره در همه ساب‌ها نمایش داده می‌شود`
      );
    },
    onError: (e) => {
      pushToast(
        "err",
        e instanceof ApiError ? e.message : "خطا در تغییر نمایش"
      );
    },
    onSettled: () => setPendingKey(null),
  });

  const unhideAll = useMutation({
    mutationFn: async () => {
      setPendingKey("__unhide_all__");
      return api<{ ok: boolean; cleared: number }>(
        "/api/admin/config-visibility/unhide-all",
        { method: "POST", body: "{}" }
      );
    },
    onSuccess: (res) => {
      const cleared = res?.cleared ?? 0;
      setItems((prev) => prev.map((it) => ({ ...it, hidden: false })));
      qc.setQueryData<Workspace>(["config-order"], (old) =>
        old
          ? {
              ...old,
              items: (old.items || []).map((it) => ({ ...it, hidden: false })),
            }
          : old
      );
      setFilter("visible");
      pushToast(
        "ok",
        cleared > 0
          ? `${toFaDigits(cleared)} کانفیگ دوباره در همه ساب‌ها نمایش داده می‌شود`
          : "کانفیگ مخفی‌ای برای نمایش نبود"
      );
    },
    onError: (e) => {
      pushToast(
        "err",
        e instanceof ApiError ? e.message : "خطا در نمایش همه"
      );
    },
    onSettled: () => setPendingKey(null),
  });

  const setFlag = useMutation({
    mutationFn: async (args: {
      row: OrderItem;
      country_code: string | null;
    }) => {
      const { row, country_code } = args;
      const key = itemKey(row);
      setPendingKey(key);
      const res = await api<{
        ok: boolean;
        location: {
          country_code: string;
          flag: string;
        } | null;
      }>("/api/admin/config-locations/endpoint", {
        method: "PUT",
        body: JSON.stringify({
          host: row.host,
          port: Number(row.port),
          match_host: (row.match_host || "").trim(),
          country_code,
        }),
      });
      return { res, row, country_code, key };
    },
    onSuccess: ({ res, row, country_code, key }) => {
      const loc = res?.location;
      const patch: Partial<OrderItem> = loc
        ? {
            country_code: loc.country_code,
            flag: loc.flag || flagEmoji(loc.country_code),
            flag_exact: true,
          }
        : {
            country_code: null,
            flag: null,
            flag_exact: false,
          };
      setItems((prev) => patchItem(prev, key, patch));
      qc.setQueryData<Workspace>(["config-order"], (old) =>
        old
          ? { ...old, items: patchItem(old.items || [], key, patch) }
          : old
      );
      setFlagRow(null);
      const ep = endpointLabel(row);
      const name = countryName(country_code) || country_code;
      pushToast(
        "ok",
        country_code
          ? `پرچم ${name} برای ${ep} روی همه ساب‌ها ست شد`
          : `پرچم ${ep} برداشته شد`
      );
    },
    onError: (e) => {
      pushToast(
        "err",
        e instanceof ApiError ? e.message : "خطا در تنظیم پرچم"
      );
    },
    onSettled: () => setPendingKey(null),
  });

  function applyProbeResults(res: ProbeOut) {
    const byKey = new Map(
      (res.results || [])
        .filter((r) => r.ok && r.country_code)
        .map((r) => [
          itemKey({
            host: r.host,
            port: r.port,
            match_host: r.match_host || "",
          }),
          r,
        ])
    );
    if (!byKey.size) return;
    setItems((prev) =>
      prev.map((it) => {
        const hit = byKey.get(itemKey(it));
        if (!hit || !hit.country_code) return it;
        return {
          ...it,
          country_code: hit.country_code,
          flag: hit.flag || flagEmoji(hit.country_code),
          flag_exact: true,
        };
      })
    );
    qc.setQueryData<Workspace>(["config-order"], (old) => {
      if (!old) return old;
      return {
        ...old,
        items: (old.items || []).map((it) => {
          const hit = byKey.get(itemKey(it));
          if (!hit || !hit.country_code) return it;
          return {
            ...it,
            country_code: hit.country_code,
            flag: hit.flag || flagEmoji(hit.country_code),
            flag_exact: true,
          };
        }),
      };
    });
  }

  const probeFlags = useMutation({
    mutationFn: async (rows: OrderItem[]) => {
      const res = await api<ProbeOut>("/api/admin/config-locations/probe", {
        method: "POST",
        body: JSON.stringify({
          overwrite: true,
          items: rows.map((it) => ({
            host: it.host,
            port: Number(it.port),
            match_host: (it.match_host || "").trim(),
            source_remark: it.source_remark || it.label || null,
            label: it.label || null,
            country_code: it.country_code || null,
          })),
        }),
        timeoutMs: 120_000,
      });
      return { res, single: rows.length === 1 ? itemKey(rows[0]) : null };
    },
    onMutate: (rows) => {
      if (rows.length === 1) setPendingKey(itemKey(rows[0]));
      else setPendingKey("__probe_all__");
    },
    onSuccess: ({ res, single }) => {
      applyProbeResults(res);
      if (single) {
        const one = res.results?.[0];
        if (one?.ok && one.country_code) {
          pushToast(
            "ok",
            `پرچم ${countryName(one.country_code) || one.country_code} تنظیم شد`
          );
        } else {
          pushToast("err", one?.detail || "کشور این کانفیگ پیدا نشد");
        }
      } else {
        pushToast(
          "ok",
          `استعلام پرچم: ${toFaDigits(res.resolved)} موفق` +
            (res.failed ? ` · ${toFaDigits(res.failed)} ناموفق` : "")
        );
      }
    },
    onError: (e) => {
      pushToast(
        "err",
        e instanceof ApiError ? e.message : "استعلام پرچم ناموفق بود"
      );
    },
    onSettled: () => setPendingKey(null),
  });

  // Run queued auto/manual bulk probe against the current list
  useEffect(() => {
    if (!wantProbe || !items.length || probeFlags.isPending) return;
    setWantProbe(false);
    probeFlags.mutate(items);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [wantProbe, items]);

  // First load with auto-flag already enabled
  useEffect(() => {
    if (!autoFlag || !items.length || autoBooted.current) return;
    autoBooted.current = true;
    setWantProbe(true);
  }, [autoFlag, items.length]);

  const busy =
    save.isPending ||
    buildSamples.isPending ||
    toggleHide.isPending ||
    setFlag.isPending ||
    unhideAll.isPending ||
    probeFlags.isPending ||
    setManualLock.isPending;

  function applyOrder(next: OrderItem[], { persist = true }: { persist?: boolean } = {}) {
    const ordered = next.map((it, i) => ({ ...it, sort_order: i }));
    setItems(ordered);
    setDirty(true);
    if (persist) {
      save.mutate(ordered);
    }
  }

  function move(from: number, to: number) {
    if (to < 0 || to >= items.length || from === to) return;
    const next = [...items];
    const [row] = next.splice(from, 1);
    next.splice(to, 0, row);
    applyOrder(next);
  }

  /** Move within the currently visible (filtered) list — not absolute neighbors. */
  function moveInFiltered(absIndex: number, direction: -1 | 1) {
    const positions = filtered.map((f) => f.index);
    const pos = positions.indexOf(absIndex);
    if (pos < 0) return;
    const targetPos = pos + direction;
    if (targetPos < 0 || targetPos >= positions.length) return;
    move(absIndex, positions[targetPos]);
  }

  /**
   * Jump by subscription #N (visible-only numbering on the page).
   * Item becomes that #; the previous #N and everything after shift down one.
   * Hidden rows between slots stay put relative to the list.
   */
  function moveToSubNumber(fromAbs: number, targetSub: number) {
    if (!Number.isFinite(targetSub) || targetSub < 1) return;
    const row = items[fromAbs];
    if (!row || row.hidden) return;

    const visibleAbs: number[] = [];
    items.forEach((it, i) => {
      if (!it.hidden) visibleAbs.push(i);
    });
    const fromPos = visibleAbs.indexOf(fromAbs);
    if (fromPos < 0) return;

    const toPos = Math.max(
      0,
      Math.min(visibleAbs.length - 1, Math.floor(targetSub) - 1)
    );
    if (fromPos === toPos) return;

    const next = [...items];
    const [moved] = next.splice(fromAbs, 1);

    // Insert so `moved` becomes the toPos-th visible item among `next`
    let seen = 0;
    let insertAt = next.length;
    for (let i = 0; i <= next.length; i++) {
      if (seen === toPos) {
        insertAt = i;
        break;
      }
      if (i < next.length && !next[i].hidden) seen += 1;
    }
    next.splice(insertAt, 0, moved);
    applyOrder(next);
  }

  function parseJumpNumber(raw: string): number | null {
    const digits = String(raw || "")
      .trim()
      .replace(/[۰-۹]/g, (d) => String("۰۱۲۳۴۵۶۷۸۹".indexOf(d)))
      .replace(/[^\d]/g, "");
    if (!digits) return null;
    const n = Number.parseInt(digits, 10);
    return Number.isFinite(n) && n >= 1 ? n : null;
  }

  function onDragStart(index: number) {
    dragIndex.current = index;
  }

  function onDragOver(e: React.DragEvent, index: number) {
    e.preventDefault();
    setOverIndex(index);
  }

  function onDrop(index: number) {
    const from = dragIndex.current;
    dragIndex.current = null;
    setOverIndex(null);
    if (from == null) return;
    move(from, index);
  }

  const missingCount = useMemo(
    () => items.filter((it) => !it.in_sample).length,
    [items]
  );
  const hiddenCount = useMemo(
    () => items.filter((it) => it.hidden).length,
    [items]
  );

  /** Same #N as subscription page (live + visible only — not missing/hidden). */
  const subNumByKey = useMemo(() => {
    const map = new Map<string, number>();
    let n = 0;
    for (const it of items) {
      if (it.hidden || !it.in_sample) continue;
      n += 1;
      map.set(itemKey(it), n);
    }
    return map;
  }, [items]);

  const filtered = useMemo(() => {
    const needleRaw = q.trim();
    const needle = needleRaw.toLowerCase();
    const needleDigits = needleRaw
      .replace(/[۰-۹]/g, (d) => String("۰۱۲۳۴۵۶۷۸۹".indexOf(d)))
      .replace(/^#/, "")
      .trim();
    return items
      .map((it, index) => ({ it, index }))
      .filter(({ it }) => {
        if (filter === "visible" && it.hidden) return false;
        if (filter === "hidden" && !it.hidden) return false;
        if (!needle) return true;
        const subN = subNumByKey.get(itemKey(it));
        const hay = [
          it.host,
          String(it.port),
          it.match_host || "",
          it.label || "",
          it.source_remark || "",
          it.protocol || "",
          ...(it.panel_names || []),
          ...(it.group_names || []),
          subN != null ? String(subN) : "",
          subN != null ? `#${subN}` : "",
          subN != null ? toFaDigits(subN) : "",
          subN != null ? `#${toFaDigits(subN)}` : "",
        ]
          .join(" ")
          .toLowerCase();
        if (hay.includes(needle)) return true;
        if (needleDigits && /^\d+$/.test(needleDigits) && subN != null) {
          return String(subN) === needleDigits;
        }
        return false;
      });
  }, [items, q, filter, subNumByKey]);

  return (
    <div className="admin-page config-order-page">
      <ToastStack toasts={toasts} onDismiss={dismissToast} />

      <header className="config-order-hero">
        <div>
          <p className="configs-kicker">سابسکریپشن</p>
          <h1 className="page-title">ترتیب کانفیگ‌ها</h1>
          <p className="page-sub">
            فهرست کانفیگ‌های پنل‌ها به‌همراه ترتیب ذخیره‌شده. وقتی تست اپ خاموش باشد،
            ترتیب ذخیره‌شده در ساب اعمال می‌شود. موارد مخفی از ساب و تست حذف می‌شوند.
          </p>
        </div>
        <div className="config-order-hero-actions">
          <button
            type="button"
            className="btn"
            disabled={busy}
            onClick={() => buildSamples.mutate()}
          >
            {buildSamples.isPending ? (
              <Loader2 size={16} className="configs-spin" />
            ) : (
              <RefreshCw size={16} />
            )}
            <span>
              {buildSamples.isPending
                ? "در حال تکمیل روی ورکر/پنل‌ها…"
                : sampleReady
                  ? "تکمیل کانفیگ‌های ناقص"
                  : "ساخت کانفیگ‌ها"}
            </span>
          </button>
          <button
            type="button"
            className="btn ghost"
            disabled={busy || !dirty || !items.length}
            onClick={() => save.mutate(items)}
          >
            {save.isPending ? (
              <Loader2 size={16} className="configs-spin" />
            ) : (
              <Save size={16} />
            )}
            <span>{save.isPending ? "در حال ذخیره…" : "ذخیره ترتیب"}</span>
          </button>
        </div>
      </header>
      <QualityStats />

      <div className="config-order-meta">
        <span>
          <ListOrdered size={14} aria-hidden />
          {toFaDigits(items.length - missingCount)} کانفیگ موجود
        </span>
        <span>
          {toFaDigits(items.filter((item) => item.in_sample && !item.hidden).length)} قابل نمایش در ساب
        </span>
        {hiddenCount > 0 && <span className="warn">{toFaDigits(hiddenCount)} مخفی</span>}
        {missingCount > 0 && <span className="muted">{toFaDigits(missingCount)} ذخیره‌شده بدون لینک موجود</span>}
        {data && (
          <span>
            پوشش {toFaDigits(data.inventory_panel_count ?? 0)} از {toFaDigits(data.active_panel_count ?? 0)} پنل فعال
          </span>
        )}
        <span className="muted">{toFaDigits(totalSample)} لینک نمونهٔ تست</span>
        {dirty ? <span className="dirty">تغییرات ذخیره‌نشده</span> : null}
      </div>

      {sampleReport ? (
        <div className="config-order-sample-report" role="status">
          <div className="config-order-sample-report-head">
            <strong>
              {sampleReport.wiped ? "نتیجه ساخت از صفر" : "نتیجه تکمیل سریع"}
            </strong>
            <span>
              {toFaDigits(sampleReport.links_count)} اندپوینت یکتا ·{" "}
              {toFaDigits(sampleReport.ok_count)}/
              {toFaDigits(sampleReport.panels_count)} پنل
              {sampleReport.targets_count
                ? ` · ${toFaDigits(sampleReport.targets_count)} هدف گروه×پنل`
                : ""}
              {sampleReport.elapsed_ms
                ? ` · ${toFaDigits(Math.round(sampleReport.elapsed_ms / 1000))}ث`
                : ""}
            </span>
            <button
              type="button"
              className="btn ghost config-order-sample-report-close"
              onClick={() => setSampleReport(null)}
              aria-label="بستن گزارش"
            >
              <X size={14} />
            </button>
          </div>
          {sampleReport.fail_count > 0 || (sampleReport.gaps_left || 0) > 0 ? (
            <ul className="config-order-sample-errors">
              {sampleReport.panels
                .filter((p) => !p.ok || (p.pending || 0) > 0 || p.error)
                .map((p) => (
                  <li key={p.panel_id}>
                    <strong>{p.panel_name}</strong>
                    <span>
                      {p.error ||
                        (!p.ok
                          ? "ناموفق"
                          : `${toFaDigits(p.pending || 0)} pending`)}
                      {p.links_count > 0
                        ? ` · ${toFaDigits(p.links_count)} لینک`
                        : ""}
                    </span>
                  </li>
                ))}
            </ul>
          ) : (
            <p className="config-order-sample-ok">
              همه پنل‌های هدف لینک دادند — لیست بالا پایدار است.
            </p>
          )}
        </div>
      ) : null}

      {items.length > 0 ? (
        <div className="config-order-toolbar">
          <label className="config-order-search">
            <Search size={15} aria-hidden />
            <input
              type="search"
              value={q}
              onChange={(e) => setQ(e.target.value)}
              placeholder="جستجو: #۲۵، دامنه، پورت، پنل…"
            />
          </label>
          <div className="configs-filters" role="group" aria-label="فیلتر نمایش">
            {(
              [
                ["all", "همه"],
                ["visible", "نمایش"],
                ["hidden", "مخفی"],
              ] as const
            ).map(([key, label]) => (
              <button
                key={key}
                type="button"
                className={filter === key ? "active" : ""}
                onClick={() => setFilter(key)}
              >
                {label}
              </button>
            ))}
          </div>
          <label className={`configs-switch${appTests ? " on" : ""}`}>
            <span className="configs-switch-label">اثر تست اپ در ترتیب ساب</span>
            <input type="checkbox" checked={appTests} disabled={setAppTests.isPending}
              onChange={() => setAppTests.mutate(!appTests)} />
            <span className="configs-switch-track" aria-hidden />
          </label>
          <label
            className={`configs-switch config-order-manual-lock${
              setManualLock.isPending ? " busy" : ""
            }${manualLock ? " on" : ""}`}
            title={
              manualLock
                ? "روشن: ترتیب ذخیره‌شدهٔ همین صفحه روی همه ساب‌ها؛ تست اپ اعمال نمی‌شود"
                : "خاموش: ترتیب بر اساس میانگین تست اپ (یک یا چند دستگاه)؛ چیدمان ۶۰/۱۸/۲ و ۲۰تای آخر هر آپدیت ساب عوض می‌شود"
            }
          >
            <span className="configs-switch-label">
              <ListOrdered size={14} />
              ترتیب دستی
            </span>
            <input
              type="checkbox"
              checked={manualLock}
              disabled={busy || setManualLock.isPending}
              onChange={() => setManualLock.mutate(!manualLock)}
              aria-label="قفل ترتیب دستی — نادیده گرفتن تست اپ"
            />
            <span className="configs-switch-track" aria-hidden />
          </label>
          <label
            className={`configs-switch config-order-auto-flag${
              probeFlags.isPending ? " busy" : ""
            }`}
            title="با روشن بودن، پرچم همه کانفیگ‌ها خودکار از نام/GeoIP گرفته می‌شود و با هر استعلام دوباره عوض می‌شود"
          >
            <span className="configs-switch-label">
              <Globe2 size={14} />
              پرچم خودکار
            </span>
            <input
              type="checkbox"
              checked={autoFlag}
              disabled={busy && !probeFlags.isPending}
              onChange={() => {
                const next = !autoFlag;
                setAutoFlag(next);
                try {
                  localStorage.setItem(AUTO_FLAG_KEY, next ? "1" : "0");
                } catch {
                  /* ignore */
                }
                if (next && items.length) {
                  autoBooted.current = true;
                  setWantProbe(true);
                }
              }}
              aria-label="استعلام خودکار پرچم همه کانفیگ‌ها"
            />
            <span className="configs-switch-track" aria-hidden />
          </label>
          <button
            type="button"
            className="btn ghost config-order-probe-all"
            disabled={busy || !items.length}
            onClick={() => {
              autoBooted.current = true;
              probeFlags.mutate(items);
            }}
            title="استعلام دوباره پرچم همه کانفیگ‌ها (جایگزین پرچم‌های فعلی)"
          >
            {probeFlags.isPending && pendingKey === "__probe_all__" ? (
              <Loader2 size={15} className="configs-spin" />
            ) : (
              <Radar size={15} />
            )}
            <span>
              {probeFlags.isPending && pendingKey === "__probe_all__"
                ? "در حال استعلام…"
                : "استعلام همه پرچم‌ها"}
            </span>
          </button>
          {hiddenCount > 0 ? (
            <button
              type="button"
              className="btn ghost config-order-unhide-all"
              disabled={busy || unhideAll.isPending}
              onClick={() => {
                if (
                  !window.confirm(
                    `${toFaDigits(hiddenCount)} کانفیگ مخفی دوباره در همه ساب‌ها نمایش داده شود؟`
                  )
                ) {
                  return;
                }
                unhideAll.mutate();
              }}
              title="همه کانفیگ‌های مخفی را به حالت نمایش در ساب برگردان"
            >
              {unhideAll.isPending ? (
                <Loader2 size={15} className="configs-spin" />
              ) : (
                <Eye size={15} />
              )}
              <span>
                {unhideAll.isPending
                  ? "در حال نمایش…"
                  : `نمایش همه در ساب (${toFaDigits(hiddenCount)})`}
              </span>
            </button>
          ) : null}
        </div>
      ) : null}

      {isLoading ? (
        <p className="muted">در حال بارگذاری…</p>
      ) : error ? (
        <p className="error">
          {error instanceof Error ? error.message : "خطا در بارگذاری"}
        </p>
      ) : items.length === 0 ? (
        <div className="config-order-empty">
          <p>هنوز کانفیگی برای چیدن نیست.</p>
          <p className="muted">
            دکمه «ساخت کانفیگ‌ها» را بزنید تا روی همه پنل‌های فعال نمونه ساخته شود.
          </p>
        </div>
      ) : filtered.length === 0 ? (
        <div className="config-order-empty">
          <p>با این فیلتر چیزی پیدا نشد</p>
        </div>
      ) : (
        <ol className="config-order-list">
          {filtered.map(({ it, index }, fi) => {
            const key = itemKey(it);
            const flagOpen =
              flagRow != null && itemKey(flagRow) === key;
            const hideBusy = pendingKey === key;
            const shown = !it.hidden;
            const subN = subNumByKey.get(key);
            const canJump = !busy && !it.hidden && subN != null;
            return (
              <li
                key={key}
                className={`config-order-row${
                  overIndex === index ? " drag-over" : ""
                }${!it.in_sample ? " missing" : ""}${
                  it.hidden ? " is-hidden" : ""
                }`}
                draggable={!flagOpen && !busy}
                onDragStart={() => onDragStart(index)}
                onDragOver={(e) => onDragOver(e, index)}
                onDrop={() => onDrop(index)}
                onDragEnd={() => {
                  dragIndex.current = null;
                  setOverIndex(null);
                }}
              >
                <span className="config-order-grip" aria-hidden>
                  <GripVertical size={16} />
                </span>
                <span
                  className={`config-order-num${
                    it.hidden || !it.in_sample ? " is-hidden-num" : ""
                  }`}
                  title={
                    !it.in_sample
                      ? "لینک زنده‌ای برای این ردیف ذخیره‌شده پیدا نشد"
                      : it.hidden
                        ? "مخفی از ساب — شماره‌ای در ساب ندارد"
                        : `شماره در ساب: #${toFaDigits(subN ?? 0)}`
                  }
                >
                  {it.hidden || !it.in_sample
                    ? "—"
                    : `#${toFaDigits(subN ?? 0)}`}
                </span>
                <div className="config-order-body">
                  <div className="config-order-title">
                    {it.label || it.source_remark ? (
                      <strong className="config-order-label">
                        {it.label || it.source_remark}
                      </strong>
                    ) : null}
                    {it.protocol ? (
                      <span className="badge muted">{it.protocol}</span>
                    ) : null}
                    {!it.in_sample ? (
                      <span className="badge warn">بدون لینک موجود</span>
                    ) : it.hidden ? (
                      <span className="badge warn">مخفی از ساب</span>
                    ) : (
                      <span className="badge ok">قابل نمایش در ساب</span>
                    )}
                  </div>
                  {it.source_remark &&
                  (it.source_remark || "").trim() !== (it.label || "").trim() ? (
                    <div
                      className="config-order-real-name"
                      title="نام واقعی از پنل اصلی"
                    >
                      <span className="config-order-real-k">نام پنل</span>
                      <span className="config-order-real-v" dir="auto">
                        {it.source_remark}
                      </span>
                    </div>
                  ) : null}
                  <div className="config-order-fp" dir="ltr">
                    <div className="config-order-fp-cell">
                      <span className="config-order-fp-k">دامنه</span>
                      <span className="config-order-fp-v" title={it.host}>
                        {it.host}
                      </span>
                    </div>
                    <div className="config-order-fp-cell port">
                      <span className="config-order-fp-k">پورت</span>
                      <span className="config-order-fp-v">
                        {toFaDigits(it.port)}
                      </span>
                    </div>
                    <div
                      className={`config-order-fp-cell host${
                        it.match_host ? "" : " empty"
                      }`}
                    >
                      <span className="config-order-fp-k">هاست / SNI</span>
                      <span
                        className="config-order-fp-v"
                        title={it.match_host || undefined}
                      >
                        {it.match_host || "—"}
                      </span>
                    </div>
                  </div>
                  {(it.panel_names.length > 0 || it.group_names.length > 0) && (
                    <div className="config-order-src">
                      {it.panel_names.length ? (
                        <span>پنل: {it.panel_names.join("، ")}</span>
                      ) : null}
                      {it.group_names.length ? (
                        <span>گروه: {it.group_names.join("، ")}</span>
                      ) : null}
                    </div>
                  )}
                </div>

                <div className="config-order-actions">
                  <div
                    className="configs-flag-wrap"
                    ref={flagOpen ? flagPopRef : undefined}
                  >
                    <button
                      type="button"
                      className={`configs-flag-btn${
                        it.country_code ? " has-flag" : ""
                      }${flagOpen ? " open" : ""}`}
                      disabled={busy}
                      onClick={() => setFlagRow(flagOpen ? null : it)}
                      title={
                        it.country_code
                          ? `پرچم: ${countryName(it.country_code)}`
                          : "انتخاب پرچم"
                      }
                      aria-label={
                        it.country_code
                          ? `پرچم ${countryName(it.country_code)}`
                          : "انتخاب پرچم"
                      }
                      aria-expanded={flagOpen}
                    >
                      {it.country_code ? (
                        <FlagImg code={it.country_code} size={30} />
                      ) : (
                        <span className="config-order-flag-empty" aria-hidden>
                          🏳️
                        </span>
                      )}
                    </button>
                    {flagOpen ? (
                      <div
                        className="configs-flag-pop"
                        role="dialog"
                        aria-label="انتخاب کشور"
                      >
                        <div className="configs-flag-pop-head">
                          <span>پرچم برای ساب</span>
                          <button
                            type="button"
                            className="modal-close"
                            onClick={() => setFlagRow(null)}
                            aria-label="بستن"
                          >
                            <X size={16} />
                          </button>
                        </div>
                        <p className="configs-flag-ep" dir="ltr">
                          {endpointLabel(it)}
                        </p>
                        <label className="configs-flag-search">
                          <Search size={14} aria-hidden />
                          <input
                            type="search"
                            value={flagQ}
                            onChange={(e) => setFlagQ(e.target.value)}
                            placeholder="جستجوی کشور…"
                            autoFocus
                          />
                        </label>
                        <button
                          type="button"
                          className={`configs-flag-none${
                            !it.flag_exact ? " active" : ""
                          }`}
                          disabled={setFlag.isPending}
                          onClick={() =>
                            setFlag.mutate({
                              row: it,
                              country_code: null,
                            })
                          }
                        >
                          <span aria-hidden>🚫</span>
                          <span>بدون پرچم</span>
                        </button>
                        <div className="configs-flag-grid">
                          {flagChoices.map((c) => {
                            const active =
                              (it.country_code || "").toUpperCase() === c.code;
                            return (
                              <button
                                key={c.code}
                                type="button"
                                className={`configs-flag-opt${
                                  active ? " active" : ""
                                }`}
                                disabled={setFlag.isPending}
                                onClick={() =>
                                  setFlag.mutate({
                                    row: it,
                                    country_code: c.code,
                                  })
                                }
                                title={c.name}
                              >
                                <FlagImg code={c.code} size={28} />
                                <small>{c.name}</small>
                              </button>
                            );
                          })}
                        </div>
                        {flagChoices.length === 0 ? (
                          <p className="configs-flag-inherited muted">
                            کشوری با این جستجو پیدا نشد
                          </p>
                        ) : null}
                        {it.flag && !it.flag_exact ? (
                          <p className="configs-flag-inherited muted">
                            پرچم فعلی از قانون کلی دامنه:پورت می‌آید — برای همین
                            هاست یک پرچم جدا انتخاب کنید یا «بدون پرچم» بزنید.
                          </p>
                        ) : null}
                      </div>
                    ) : null}
                  </div>

                  <button
                    type="button"
                    className={`config-order-probe-one${
                      hideBusy && probeFlags.isPending ? " busy" : ""
                    }`}
                    disabled={busy}
                    onClick={(e) => {
                      e.stopPropagation();
                      setFlagRow(null);
                      probeFlags.mutate([it]);
                    }}
                    title="استعلام پرچم این کانفیگ"
                    aria-label="استعلام پرچم این کانفیگ"
                  >
                    {hideBusy && probeFlags.isPending ? (
                      <Loader2 size={14} className="configs-spin" />
                    ) : (
                      <Radar size={14} />
                    )}
                  </button>

                  <label
                    className={`configs-switch${hideBusy ? " busy" : ""}`}
                    title={
                      shown
                        ? "الان در ساب هست — برای مخفی کردن بزنید"
                        : "مخفی است — برای نمایش بزنید"
                    }
                  >
                    <span className="configs-switch-label">
                      {shown ? (
                        <>
                          <Eye size={14} />
                          نمایش
                        </>
                      ) : (
                        <>
                          <EyeOff size={14} />
                          مخفی
                        </>
                      )}
                    </span>
                    <input
                      type="checkbox"
                      checked={shown}
                      disabled={busy}
                      onChange={() => toggleHide.mutate(it)}
                      aria-label={
                        shown
                          ? `مخفی کردن ${key} از ساب`
                          : `نمایش ${key} در ساب`
                      }
                    />
                    <span className="configs-switch-track" aria-hidden />
                  </label>

                  <div className="config-order-move">
                    <button
                      type="button"
                      className="btn ghost sm icon"
                      disabled={busy || fi === 0}
                      onClick={() => moveInFiltered(index, -1)}
                      aria-label="بالاتر"
                      title="بالاتر"
                    >
                      <ArrowUp size={15} />
                    </button>
                    <input
                      className="config-order-jump"
                      type="text"
                      inputMode="numeric"
                      enterKeyHint="done"
                      disabled={!canJump}
                      placeholder={subN != null ? toFaDigits(subN) : "—"}
                      aria-label="برو به شماره ساب"
                      title={
                        canJump
                          ? "شماره مقصد را بنویس و Enter بزن — جای همان # می‌رود و بقیه یکی پایین می‌آیند"
                          : "برای کانفیگ مخفی جابه‌جایی با شماره ممکن نیست"
                      }
                      onClick={(e) => e.stopPropagation()}
                      onMouseDown={(e) => e.stopPropagation()}
                      onFocus={(e) => e.currentTarget.select()}
                      onKeyDown={(e) => {
                        if (e.key !== "Enter") return;
                        e.preventDefault();
                        e.stopPropagation();
                        const n = parseJumpNumber(e.currentTarget.value);
                        if (n == null) return;
                        moveToSubNumber(index, n);
                        e.currentTarget.value = "";
                        e.currentTarget.blur();
                      }}
                    />
                    <button
                      type="button"
                      className="btn ghost sm icon"
                      disabled={busy || fi >= filtered.length - 1}
                      onClick={() => moveInFiltered(index, 1)}
                      aria-label="پایین‌تر"
                      title="پایین‌تر"
                    >
                      <ArrowDown size={15} />
                    </button>
                  </div>
                </div>
              </li>
            );
          })}
        </ol>
      )}

      {items.length > 0 && (
        <footer className="config-order-foot">
          <button
            type="button"
            className="btn"
            disabled={busy || !dirty}
            onClick={() => save.mutate(items)}
          >
            {save.isPending ? (
              <Loader2 size={16} className="configs-spin" />
            ) : (
              <Save size={16} />
            )}
            <span>{save.isPending ? "در حال ذخیره…" : "ذخیره ترتیب"}</span>
          </button>
        </footer>
      )}
    </div>
  );
}
