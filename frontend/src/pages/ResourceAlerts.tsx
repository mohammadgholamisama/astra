import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { BellRing, Cpu, MemoryStick, Send, Save, Eye, EyeOff, RefreshCw } from "lucide-react";
import { api } from "../lib/api";
import "./resource-alerts.css";

const endpoint = "/api/admin/resource-alerts";
type Settings = { kinds: string[]; enabled: boolean; chat_id: string; has_token: boolean; cpu: number; ram: number; minutes: number; report_interval_minutes: number; ping_limit_ms: number };
type Metric = { sent: boolean; since?: number };
type Row = {
  key: string; kind: string; name: string; host: string; error?: string; time: number;
  cpu?: number; ram?: number; used?: number; total?: number; metrics: Record<string, Metric>;
  last_good?: { cpu: number; ram: number; time: number };
  ping_ms?: number | null;
  ping_port?: number;
  ping_error?: string;
  worker_ping_ms?: number | null;
  worker_ping_port?: number;
  worker_ping_error?: string | null;
  worker_name?: string;
};
type Report = { settings: Settings; rows: Row[]; delivery_error: boolean };
const groups = { cluster: "کلاستر", worker: "ورکرها", panel: "پنل‌ها" };
const digits = (n: number) => n.toLocaleString("fa-IR");

function Usage({ row, field }: { row: Row; field: "cpu" | "ram" }) {
  const value = row[field];
  if (value == null) {
    const previous = row.last_good;
    return previous ? <small title="آخرین نمونهٔ موفق">
      {digits(previous[field])}٪ · {new Date(previous.time * 1000).toLocaleTimeString("fa-IR")}
    </small> : <span>—</span>;
  }
  const m = row.metrics[field];
  return <div className="ra-meter" style={{ color: m.sent ? "var(--danger)" : m.since ? "var(--warn)" : "var(--accent)" }}>
    <b>{digits(value)}٪</b><div><i style={{ width: value + "%" }} /></div>
  </div>;
}

function Ping({ value, port, error, source, high }: {
  value?: number | null; port?: number; error?: string | null; source: string; high: boolean;
}) {
  return <td title={port ? `زمان اتصال TCP به پورت ${port} از ${source}` : undefined}>
    {value != null
      ? <><b style={{color: high ? "var(--warn)" : undefined}}>{digits(value)}</b> میلی‌ثانیه
          {port != null && <small>{source} · پورت {digits(port)}</small>}</>
      : error ? <small>{error}</small> : "—"}
  </td>;
}

export default function ResourceAlerts() {
  const query = useQuery({ queryKey: ["resource-alerts"], queryFn: () => api<Report>(endpoint), refetchInterval: 10000 });
  const [instant, setInstant] = useState<Row[]>([]);
  const [sampling, setSampling] = useState(true);
  const [sampleError, setSampleError] = useState("");
  useEffect(() => {
    let mounted = true;
    api<Row[]>(endpoint + "/sample", { method: "POST", timeoutMs: 40000 })
      .then(rows => { if (mounted) setInstant(rows); })
      .catch(error => {
        if (mounted) setSampleError(error instanceof Error ? error.message : "نمونه‌گیری ناموفق بود");
      })
      .finally(() => { if (mounted) setSampling(false); });
    return () => { mounted = false; };
  }, []);

  const [pendingRows, setPendingRows] = useState<Set<string>>(new Set());
  const [rowErrors, setRowErrors] = useState<Record<string, string>>({});
  const [draft, setDraft] = useState<Settings>();
  const [token, setToken] = useState("");
  const [visible, setVisible] = useState(false);
  const [busy, setBusy] = useState("");
  const [notice, setNotice] = useState({ text: "", error: false });
  const config = draft ?? query.data?.settings;
  if (!query.data || !config) return <p role="status">{query.isError ? "دریافت تنظیمات ناموفق بود" : "در حال دریافت تنظیمات…"}</p>;
  const { delivery_error } = query.data;
  const current = new Map(query.data.rows.map(r => [r.key, r]));
  for (const r of instant) {
    const saved = current.get(r.key);
    if (!saved || r.time >= saved.time) {
      const lastGood = saved?.cpu != null && saved.ram != null
        ? { cpu: saved.cpu, ram: saved.ram, time: saved.time }
        : saved?.last_good;
      current.set(r.key, { ...r, last_good: r.last_good ?? lastGood });
    }
  }
  const rows = [...current.values()].filter(r => config.kinds.includes(r.kind));
  const retryRow = async (row: Row) => {
    setPendingRows(prev => new Set(prev).add(row.key));
    setRowErrors(prev => ({ ...prev, [row.key]: "" }));
    try {
      const id = row.key.slice(row.kind.length + 1);
      const fresh = await api<Row>(`${endpoint}/sample/${row.kind}/${id}`, {
        method: "POST",
        timeoutMs: 40000,
      });
      if (fresh.error) {
        fresh.last_good = row.cpu != null && row.ram != null
          ? { cpu: row.cpu, ram: row.ram, time: row.time }
          : row.last_good;
      }
      setInstant(prev => [...prev.filter(r => r.key !== row.key), fresh]);
    } catch (error) {
      setRowErrors(prev => ({ ...prev, [row.key]: error instanceof Error ? error.message : "نمونه‌گیری ناموفق بود" }));
    } finally {
      setPendingRows(prev => {
        const next = new Set(prev);
        next.delete(row.key);
        return next;
      });
    }
  };
  const reportNow = async () => {
    setBusy("report");
    setNotice({ text: "در حال دریافت آمار زنده…", error: false });
    const results = await Promise.all(config.kinds.map(async kind => {
      try {
        const result = await api<{rows: Row[]; sent: boolean}>(endpoint + "/report/" + kind, {
          method: "POST", body: JSON.stringify({ ...config, token }), timeoutMs: 65000,
        });
        setInstant(prev => [...prev.filter(r => r.kind !== kind), ...result.rows]);
        return result.sent ? "" : groups[kind as keyof typeof groups];
      } catch (err) {
        return err instanceof Error ? err.message : "خطای دریافت گزارش";
      }
    }));
    const errors = [...new Set(results.filter(Boolean))];
    setNotice({ error: !!errors.length, text: errors.length ? "ارسال ناموفق · " + errors.join("، ") : "گزارش زنده در صفحه و تلگرام به‌روز شد" });
    setBusy("");
  };
  const change = (patch: Partial<Settings>) => {
    setDraft({ ...config, ...patch });
    setNotice({ text: "", error: false });
  };
  const submit = async (test: boolean) => {
    setBusy(test ? "test" : "save");
    try {
      const result = await api<Settings>(endpoint + (test ? "/test" : ""), {
        method: test ? "POST" : "PUT",
        body: JSON.stringify({ ...config, token }),
      });
      if (!test) {
        setToken("");
        setVisible(false);
        setDraft(result);
        await query.refetch();
        setDraft(undefined);
      }
      setNotice({ text: test ? "پیام آزمایشی ارسال شد" : "تنظیمات ذخیره شد", error: false });
    } catch (e) {
      setNotice({ text: e instanceof Error ? e.message : "درخواست ناموفق بود", error: true });
    } finally { setBusy(""); }
  };
  return <div className="admin-page ra" dir="rtl">
    <header><div><h1 className="page-title">هشدار منابع</h1>
      <p className="page-sub">پایش پردازنده و رم سرورها و ارسال هشدار به تلگرام</p></div>
      <span className="ra-state">{query.data.settings.enabled ? "پایش فعال" : "پایش خاموش"}</span>
    </header>
    {sampling && <p role="status">در حال نمونه‌گیری تازه از سرورها…</p>}
    {sampleError && <p role="alert">{sampleError}</p>}
    <form onSubmit={e => { e.preventDefault(); void submit(false); }}>
      <fieldset disabled={!!busy}>
        <div className="ra-targets">
          <strong>دسته‌های اعلان</strong>
          {Object.entries(groups).map(([key, title]) => {
            const checked = config.kinds.includes(key);
            return <label key={key} className={checked ? "selected" : ""}>
              <input type="checkbox" checked={checked} disabled={checked && config.kinds.length === 1}
                onChange={() => change({ kinds: checked ? config.kinds.filter(k => k !== key) : [...config.kinds, key] })}/>
              {title}
            </label>;
          })}
          <button type="button" className="ra-test" onClick={() => void reportNow()}>
            <Send size={16}/>{busy === "report" ? "دریافت آمار…" : "گزارش فوری در صفحه و تلگرام"}
          </button>
        </div>
        <section>
          <h2><Send size={19}/> مقصد تلگرام</h2>
          <label>توکن ربات
            <div className="ra-secret"><input type={visible ? "text" : "password"} autoComplete="new-password" dir="ltr"
              placeholder={config.has_token ? "ذخیره شده · برای تغییر وارد کنید" : "123456789:AA…"}
              value={token} onChange={e => { setToken(e.target.value); change({}); }} />
              <button type="button" aria-label="نمایش یا پنهان کردن توکن" onClick={() => setVisible(!visible)}>
                {visible ? <EyeOff size={17}/> : <Eye size={17}/>}
              </button></div>
          </label>
          <label>آیدی عددی تلگرام<input dir="ltr" inputMode="numeric" placeholder="123456789" value={config.chat_id}
            onChange={e => change({ chat_id: e.target.value })}/></label>
          <p>ابتدا در گفت‌وگو با ربات، دستور <bdi>/start</bdi> را بفرستید.</p>
          <button type="button" className="ra-test" onClick={() => void submit(true)}>
            <Send size={16}/>{busy === "test" ? "در حال ارسال…" : "ارسال پیام آزمایشی"}
          </button>
        </section>
        <section>
          <h2><BellRing size={19}/> شرایط هشدار</h2>
          {(["cpu","ram","minutes"] as const).map(field => {
            const max = field === "minutes" ? 60 : 100;
            const label = { cpu: "حد پردازنده", ram: "حد حافظهٔ رم", minutes: "چند دقیقه بالای حد بماند تا هشدار بفرستد؟" }[field];
            return <div key={field} className="ra-threshold">
              <label>{field === "cpu" ? <Cpu size={17}/> : field === "ram" ? <MemoryStick size={17}/> : null}
                {label}
                <input type="number" min={1} max={max} required value={config[field] || ""}
                  onChange={e => change({ [field]: Number(e.target.value) })}/>
                {field === "minutes" ? "دقیقه" : "٪"}
              </label>
              <input type="range" dir="ltr" min={1} max={max} aria-label={label} value={config[field]}
                onChange={e => change({ [field]: Number(e.target.value) })}/>
            </div>;
          })}
          <div className="ra-threshold">
            <label>
              حد هشدار پینگ
              <input type="number" min={0} max={3000} required value={config.ping_limit_ms}
                onChange={e => change({ ping_limit_ms: Number(e.target.value) })}/>
              میلی‌ثانیه
            </label>
            <p>صفر یعنی خاموش. برای پنل‌ها، پینگ آسترا و ورکر جدا بررسی می‌شوند و هر مسیر که به مدت تعیین‌شده روی حد یا بالاتر بماند، در تلگرام اعلام می‌شود.</p>
          </div>
          <div className="ra-periodic">
            <label>
              <input type="checkbox" role="switch" checked={config.report_interval_minutes !== 0}
                onChange={e => change({ report_interval_minutes: e.target.checked ? 15 : 0 })}/>
              گزارش خودکار تلگرام
            </label>
            {config.report_interval_minutes !== 0 && <label>
              گزارش هر
              <input type="number" min={1} max={1440} required value={config.report_interval_minutes > 0 ? config.report_interval_minutes : ""}
                onChange={e => change({ report_interval_minutes: Number(e.target.value) || -1 })}/>
              دقیقه
            </label>}
            <p>گزارش دسته‌های انتخاب‌شده حتی وقتی مصرف عادی است ارسال می‌شود. اولین گزارش پس از یک بازهٔ کامل می‌رسد.</p>
          </div>
        </section>
        <footer>
          <label><input type="checkbox" role="switch" checked={config.enabled} onChange={e => change({ enabled: e.target.checked })}/>هشدار عبور از حد مصرف یا پینگ</label>
          <span role="status" style={{color: notice.error ? "var(--danger)" : "var(--ok)"}}>{notice.text}</span>
          <button className="ra-save"><Save size={17}/>{busy === "save" ? "در حال ذخیره…" : "ذخیره تنظیمات"}</button>
        </footer>
      </fieldset>
    </form>
    {delivery_error && <p role="alert">ارسال به تلگرام ناموفق بود. در دور بعد دوباره تلاش می‌شود.</p>}
    {query.isError && <p role="alert">ارتباط با پنل قطع شده است. آخرین داده‌های دریافت‌شده نمایش داده می‌شود.</p>}
    {query.data.settings.enabled && !rows.length && <p>در انتظار نخستین نمونه‌گیری…</p>}
    {Object.entries(groups).map(([kind, title]) => {
      const list = rows.filter(r => r.kind === kind);
      if (!list.length) return null;
      return <section className="ra-table" key={kind}>
        <h2>{title} · {digits(list.length)}</h2>
        <div><table><thead><tr><th>سرور</th><th>پینگ از آسترا</th>{kind === "panel" && <th>پینگ از ورکر</th>}<th>پردازنده</th><th>رم</th><th>وضعیت</th><th>آخرین بررسی</th><th>نمونه‌گیری</th></tr></thead>
          <tbody>{list.map(r => <tr key={r.key}>
            <td><bdi>{r.name}</bdi><small dir="ltr">{r.host}</small></td>
            <Ping value={r.ping_ms} port={r.ping_port} error={r.ping_error} source="آسترا"
              high={config.ping_limit_ms > 0 && (r.ping_ms ?? 0) >= config.ping_limit_ms}/>
            {kind === "panel" && <Ping value={r.worker_ping_ms} port={r.worker_ping_port}
              error={r.worker_ping_error} source={r.worker_name || "ورکر"}
              high={config.ping_limit_ms > 0 && (r.worker_ping_ms ?? 0) >= config.ping_limit_ms}/>}
            <td><Usage row={r} field="cpu"/></td>
            <td><Usage row={r} field="ram"/>{r.total != null && <small dir="ltr">{r.used} / {r.total} GiB</small>}</td>
            <td>{Date.now()/1000-r.time > 100 ? "داده قدیمی" : Object.values(r.metrics).some(m => m.sent)
              ? "هشدار فعال" : r.error || ((r.cpu ?? 0) >= config.cpu || (r.ram ?? 0) >= config.ram
                || config.ping_limit_ms > 0 && Math.max(r.ping_ms ?? 0, r.worker_ping_ms ?? 0) >= config.ping_limit_ms
                ? "بالای آستانه" : "عادی")}</td>
            <td>{new Date(r.time*1000).toLocaleTimeString("fa-IR")}</td>
            <td>
              <button type="button" className="ra-test" disabled={pendingRows.has(r.key)}
                aria-label={`نمونه‌گیری دوبارهٔ ${r.name}`} onClick={() => void retryRow(r)}>
                <RefreshCw size={15}/>{pendingRows.has(r.key) ? "در حال بررسی…" : "بررسی دوباره"}
              </button>
              {rowErrors[r.key] && <small role="alert">{rowErrors[r.key]}</small>}
            </td>
          </tr>)}</tbody>
        </table></div>
      </section>;
    })}
  </div>;
}
