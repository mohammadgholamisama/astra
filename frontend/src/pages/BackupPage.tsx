import { FormEvent, useCallback, useEffect, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import {
  AlertTriangle,
  Archive,
  Bot,
  CheckCircle2,
  Clock,
  Database,
  Download,
  FileArchive,
  Loader2,
  Send,
  ShieldCheck,
  Upload,
  X,
} from "lucide-react";
import { ApiError, api } from "../lib/api";
import { toFaDigits } from "../lib/format";
import { useAuth } from "../store/auth";

type BackupCache = {
  ready?: boolean;
  building?: boolean;
  bytes?: number;
  age_sec?: number | null;
  filename?: string | null;
  error?: string | null;
};

type TelegramBackupSettings = {
  configured?: boolean;
  bot_token_set?: boolean;
  bot_token_masked?: string;
  chat_id?: string;
  interval_min?: number;
  enabled?: boolean;
  min_interval_min?: number;
  max_interval_min?: number;
  max_file_mb?: number;
  local_api?: boolean;
  last_sent_at?: string | null;
  last_ok?: boolean | null;
  last_error?: string | null;
  last_filename?: string | null;
  last_bytes?: number | null;
  last_parts?: number | null;
  sending?: boolean;
  progress_phase?: string;
  progress_pct?: number;
  progress_label?: string;
  progress_part_i?: number | null;
  progress_part_n?: number | null;
};

type BackupStatus = {
  supported: boolean;
  dialect: string;
  path_name?: string;
  size_bytes?: number | null;
  exists?: boolean;
  format?: string;
  max_upload_bytes?: number;
  message?: string | null;
  app_version?: string;
  includes?: string[];
  tools_ok?: boolean;
  pg_dump?: boolean;
  pg_restore?: boolean;
  cache?: BackupCache;
  telegram?: TelegramBackupSettings;
};

type BackupPrepare = {
  ok?: boolean;
  ready?: boolean;
  building?: boolean;
  bytes?: number;
  filename?: string | null;
  error?: string | null;
};

type RestoreResult = {
  ok: boolean;
  message: string;
  manifest?: {
    format?: string;
    created_at?: string;
    panel?: string;
    dialect?: string;
    db_size?: number;
    app_version?: string;
  };
  safety_copy?: string;
};

function formatBytes(n: number | undefined | null): string {
  const v = Number(n) || 0;
  if (v <= 0) return "۰";
  const units = ["بایت", "کیلوبایت", "مگابایت", "گیگابایت"];
  let x = v;
  let i = 0;
  while (x >= 1024 && i < units.length - 1) {
    x /= 1024;
    i += 1;
  }
  const num = x >= 100 ? x.toFixed(0) : x >= 10 ? x.toFixed(1) : x.toFixed(2);
  return `${toFaDigits(num)} ${units[i]}`;
}

function formatUtcFa(iso: string | null | undefined): string {
  if (!iso) return "—";
  try {
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso;
    return toFaDigits(
      d.toLocaleString("fa-IR", {
        year: "numeric",
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
      })
    );
  } catch {
    return iso;
  }
}

export default function BackupPage() {
  const qc = useQueryClient();
  const logout = useAuth((s) => s.logout);
  const nav = useNavigate();
  const fileRef = useRef<HTMLInputElement>(null);
  const [files, setFiles] = useState<File[]>([]);
  const [confirmText, setConfirmText] = useState("");
  const [dragOver, setDragOver] = useState(false);
  const [msg, setMsg] = useState<{ type: "ok" | "err"; text: string } | null>(null);
  const [downloading, setDownloading] = useState(false);
  const [tgToken, setTgToken] = useState("");
  const [tgChatId, setTgChatId] = useState("");
  const [tgInterval, setTgInterval] = useState("180");
  const [tgEnabled, setTgEnabled] = useState(false);
  const [tgHydrated, setTgHydrated] = useState(false);
  const [tgSendingLocal, setTgSendingLocal] = useState(false);

  const { data: status, isLoading, error, refetch } = useQuery({
    queryKey: ["backup-status"],
    queryFn: () => api<BackupStatus>("/api/admin/backup/status"),
    refetchInterval: (q) => {
      const tg = q.state.data?.telegram;
      return tg?.sending || tgSendingLocal ? 1000 : false;
    },
  });

  const tg = status?.telegram;

  useEffect(() => {
    if (!tg || tgHydrated) return;
    setTgChatId(tg.chat_id || "");
    setTgInterval(String(tg.interval_min && tg.interval_min > 0 ? tg.interval_min : 180));
    setTgEnabled(Boolean(tg.enabled));
    setTgHydrated(true);
  }, [tg, tgHydrated]);

  const pickFiles = useCallback((next: FileList | File[] | null) => {
    if (!next || (Array.isArray(next) ? next.length === 0 : next.length === 0)) {
      setFiles([]);
      return;
    }
    const list = Array.from(next as FileList | File[]);
    const bad = list.find((f) => !f.name.toLowerCase().endsWith(".zip"));
    if (bad) {
      setMsg({
        type: "err",
        text: "فقط ZIP کامل یا بخش‌های .part تلگرام را انتخاب کنید",
      });
      return;
    }
    setFiles(list);
    setMsg(null);
  }, []);

  const restore = useMutation({
    mutationFn: async () => {
      if (!files.length) throw new Error("فایل بک‌آپ را انتخاب کنید");
      const fd = new FormData();
      for (const f of files) fd.append("files", f);
      return api<RestoreResult>("/api/admin/backup/restore", {
        method: "POST",
        body: fd,
        // Full dump restore can take a long time on large panels
        timeoutMs: 45 * 60 * 1000,
      });
    },
    onSuccess: (res) => {
      setMsg({
        type: "ok",
        text:
          res.message +
          (res.safety_copy ? ` · کپی ایمنی: ${res.safety_copy}` : ""),
      });
      setFiles([]);
      setConfirmText("");
      if (fileRef.current) fileRef.current.value = "";
      qc.clear();
      window.setTimeout(() => {
        logout();
        nav("/login", { replace: true });
      }, 2200);
    },
    onError: (e: Error) => {
      setMsg({
        type: "err",
        text: e instanceof ApiError ? e.message : e.message,
      });
    },
  });

  async function downloadBackup() {
    setMsg(null);
    setDownloading(true);
    const token = localStorage.getItem("astra_token");
    const headers: Record<string, string> = {};
    if (token) headers.Authorization = `Bearer ${token}`;
    const ac = new AbortController();
    const timer = window.setTimeout(() => ac.abort(), 45 * 60 * 1000);
    try {
      // 1) Prepare in background so Cloudflare never waits on pg_dump.
      setMsg({
        type: "ok",
        text: "در حال آماده‌سازی اسنپ‌شات کامل دیتابیس…",
      });
      await api<BackupPrepare>("/api/admin/backup/prepare", {
        method: "POST",
        timeoutMs: 20_000,
      });

      // 2) Poll until ready (dump continues on server).
      let readyBytes = 0;
      let readyName = "";
      for (let i = 0; i < 180; i++) {
        if (ac.signal.aborted) throw new DOMException("Aborted", "AbortError");
        const st = await api<BackupPrepare>("/api/admin/backup/prepare", {
          method: "GET",
          timeoutMs: 15_000,
        });
        if (st.error && !st.building && !st.ready) {
          throw new Error(st.error);
        }
        if (st.ready) {
          readyBytes = Number(st.bytes || 0);
          readyName = String(st.filename || "");
          break;
        }
        const n = Number(st.bytes || 0);
        setMsg({
          type: "ok",
          text: n > 0
            ? `در حال ساخت بک‌آپ کامل… (${formatBytes(n)})`
            : "در حال ساخت بک‌آپ کامل روی سرور…",
        });
        await new Promise((r) => window.setTimeout(r, 2000));
      }

      // 3) Fast download of the cached zip.
      setMsg({
        type: "ok",
        text: readyBytes > 0
          ? `در حال دانلود (${formatBytes(readyBytes)})…`
          : "در حال دانلود بک‌آپ…",
      });
      const res = await fetch("/api/admin/backup", {
        headers,
        signal: ac.signal,
        cache: "no-store",
      });
      if (!res.ok) {
        let message = res.statusText || "دانلود ناموفق";
        try {
          const j = await res.json();
          const d = j?.detail;
          if (typeof d === "string") message = d;
          else if (d && typeof d === "object" && d.message) message = String(d.message);
        } catch {
          if (res.status === 409) {
            message = "بک‌آپ هنوز آماده نیست — چند ثانیه بعد دوباره بزنید";
          } else if (res.status === 502 || res.status === 504) {
            message = "تایم‌اوت پروکسی — دوباره دانلود را بزنید (فایل روی سرور آماده می‌ماند)";
          } else if (res.status >= 500) {
            message = "ساخت بک‌آپ روی سرور خطا داد";
          }
        }
        throw new Error(message);
      }
      const totalHdr = res.headers.get("X-Astra-Backup-Bytes") || res.headers.get("Content-Length");
      const total = totalHdr ? Number(totalHdr) : readyBytes;
      if (total > 0) {
        setMsg({ type: "ok", text: `در حال دانلود بک‌آپ (${formatBytes(total)})…` });
      }
      const blob = await res.blob();
      if (!blob || blob.size < 64) {
        throw new Error("فایل بک‌آپ خالی برگشت — دوباره تلاش کنید");
      }
      const cd = res.headers.get("Content-Disposition") || "";
      const match = /filename\*?=(?:UTF-8''|")?([^\";]+)/i.exec(cd);
      const rawName = match ? decodeURIComponent(match[1].replace(/"/g, "")) : "";
      const filename = rawName || readyName || `Astra-backup-${Date.now()}.zip`;

      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
      setMsg({
        type: "ok",
        text: `دانلود شد: ${filename} (${formatBytes(blob.size)}) — برای انتقال کامل پنل آماده است`,
      });
      void refetch();
    } catch (e) {
      const aborted =
        (e instanceof DOMException && e.name === "AbortError") ||
        (e instanceof Error && e.name === "AbortError");
      const raw = e instanceof Error ? e.message : "دانلود بک‌آپ ناموفق بود";
      setMsg({
        type: "err",
        text: aborted
          ? "زمان ساخت/دانلود بک‌آپ تمام شد — دوباره تلاش کنید"
          : /failed to fetch|networkerror|load failed/i.test(raw)
            ? "ارتباط قطع شد — اگر ساخت تمام شده باشد با زدن دوباره فقط دانلود می‌شود"
            : raw,
      });
    } finally {
      window.clearTimeout(timer);
      setDownloading(false);
    }
  }

  function onRestoreSubmit(e: FormEvent) {
    e.preventDefault();
    setMsg(null);
    if (confirmText.trim() !== "بازیابی") {
      setMsg({ type: "err", text: "برای تأیید، دقیقاً کلمه «بازیابی» را بنویسید" });
      return;
    }
    restore.mutate();
  }

  const saveTelegram = useMutation({
    mutationFn: () => {
      const interval = Number(tgInterval);
      if (!Number.isFinite(interval) || interval < 0) {
        throw new Error("بازه زمانی نامعتبر است");
      }
      const body: Record<string, unknown> = {
        chat_id: tgChatId.trim(),
        interval_min: Math.floor(interval),
        enabled: tgEnabled && Math.floor(interval) > 0,
      };
      if (tgToken.trim()) body.bot_token = tgToken.trim();
      return api<TelegramBackupSettings>("/api/admin/backup/telegram", {
        method: "PUT",
        body: JSON.stringify(body),
      });
    },
    onSuccess: (res) => {
      setTgToken("");
      setTgChatId(res.chat_id || "");
      setTgInterval(String(res.interval_min && res.interval_min > 0 ? res.interval_min : 180));
      setTgEnabled(Boolean(res.enabled));
      setMsg({
        type: "ok",
        text: res.enabled
          ? `ذخیره شد — بک‌آپ خودکار هر ${toFaDigits(String(res.interval_min))} دقیقه به تلگرام می‌رود`
          : "ذخیره شد — ارسال خودکار خاموش است (می‌توانید «همین الان» بزنید)",
      });
      void qc.invalidateQueries({ queryKey: ["backup-status"] });
    },
    onError: (e: Error) => {
      setMsg({
        type: "err",
        text: e instanceof ApiError ? e.message : e.message,
      });
    },
  });

  const testTelegram = useMutation({
    mutationFn: () =>
      api<{ ok?: boolean; message?: string; bot_username?: string }>(
        "/api/admin/backup/telegram/test",
        { method: "POST", timeoutMs: 45_000 }
      ),
    onSuccess: (res) => {
      setMsg({
        type: "ok",
        text:
          res.message ||
          (res.bot_username
            ? `اتصال برقرار است (@${res.bot_username})`
            : "پیام تست ارسال شد"),
      });
      void qc.invalidateQueries({ queryKey: ["backup-status"] });
    },
    onError: (e: Error) => {
      setMsg({
        type: "err",
        text: e instanceof ApiError ? e.message : e.message,
      });
    },
  });

  const sendTelegram = useMutation({
    mutationFn: async () => {
      setTgSendingLocal(true);
      setMsg(null);
      const started = await api<{ ok?: boolean; started?: boolean; message?: string }>(
        "/api/admin/backup/telegram/send?force=true",
        { method: "POST", timeoutMs: 30_000 }
      );
      // Poll until background send finishes.
      let lastLabel = started.message || "ارسال شروع شد…";
      for (let i = 0; i < 900; i++) {
        await new Promise((r) => window.setTimeout(r, 1000));
        const st = await api<BackupStatus>("/api/admin/backup/status", {
          timeoutMs: 15_000,
        });
        qc.setQueryData(["backup-status"], st);
        const t = st.telegram;
        if (t?.progress_label) lastLabel = t.progress_label;
        if (!t?.sending) {
          if (t?.last_ok === false) {
            throw new Error(t.last_error || lastLabel || "ارسال ناموفق");
          }
          return {
            ok: true,
            filename: t?.last_filename || undefined,
            bytes: t?.last_bytes || undefined,
            parts: t?.last_parts || undefined,
            label: lastLabel,
          };
        }
      }
      throw new Error("زمان ارسال تمام شد — وضعیت را از تلگرام چک کنید");
    },
    onSuccess: (res) => {
      setTgSendingLocal(false);
      const parts =
        res.parts && res.parts > 1
          ? ` · ${toFaDigits(String(res.parts))} بخش (برای بازیابی همه را با هم انتخاب کنید)`
          : "";
      setMsg({
        type: "ok",
        text:
          res.label ||
          `بک‌آپ کامل به تلگرام ارسال شد: ${res.filename || "فایل"}${
            res.bytes ? ` (${formatBytes(res.bytes)})` : ""
          }${parts}`,
      });
      void qc.invalidateQueries({ queryKey: ["backup-status"] });
    },
    onError: (e: Error) => {
      setTgSendingLocal(false);
      setMsg({
        type: "err",
        text: e instanceof ApiError ? e.message : e.message,
      });
      void qc.invalidateQueries({ queryKey: ["backup-status"] });
    },
  });

  function onTelegramSave(e: FormEvent) {
    e.preventDefault();
    setMsg(null);
    saveTelegram.mutate();
  }

  const tgBusy =
    saveTelegram.isPending ||
    testTelegram.isPending ||
    sendTelegram.isPending ||
    tgSendingLocal ||
    Boolean(tg?.sending);
  const canTestOrSend =
    Boolean(tg?.configured || (tgToken.trim() && tgChatId.trim()) || tg?.bot_token_set) &&
    Boolean(tgChatId.trim() || tg?.chat_id);
  const tgProgressPct = Math.max(
    0,
    Math.min(100, Number(tg?.progress_pct || (tgBusy && sendTelegram.isPending ? 5 : 0)))
  );
  const tgProgressLabel =
    tg?.progress_label ||
    (tgBusy && (sendTelegram.isPending || tg?.sending)
      ? "در حال ارسال بک‌آپ به تلگرام…"
      : "");
  const filesTotalBytes = files.reduce((s, f) => s + (f.size || 0), 0);

  const canRestore =
    files.length > 0 &&
    confirmText.trim() === "بازیابی" &&
    !restore.isPending &&
    status?.supported !== false;

  const confirmOk = confirmText.trim() === "بازیابی";

  return (
    <div className="admin-page backup-page">
      <header className="backup-hero">
        <div className="backup-hero-copy">
          <p className="backup-kicker">انتقال امن پنل</p>
          <h1 className="page-title">بک‌آپ و بازیابی</h1>
          <p className="page-sub">
            اسنپ‌شات کامل دیتابیس (SQLite یا PostgreSQL) برای جابه‌جایی سرور: کاربران، مصرف،
            گروه‌ها، پنل‌ها، ورکرها، ادمین، تنظیمات و بقیه جداول — دانلود مستقیم یا ارسال به تلگرام.
          </p>
        </div>
        <ol className="backup-steps" aria-label="مراحل">
          <li>
            <span className="backup-step-num">۱</span>
            <span>دانلود / تلگرام</span>
          </li>
          <li>
            <span className="backup-step-num">۲</span>
            <span>انتقال فایل</span>
          </li>
          <li>
            <span className="backup-step-num">۳</span>
            <span>بازیابی</span>
          </li>
        </ol>
      </header>

      {msg && (
        <div className={`backup-toast ${msg.type}`} role="status">
          {msg.type === "ok" ? <CheckCircle2 size={18} /> : <AlertTriangle size={18} />}
          <p>{msg.text}</p>
          <button
            type="button"
            className="backup-toast-close"
            onClick={() => setMsg(null)}
            aria-label="بستن"
          >
            <X size={16} />
          </button>
        </div>
      )}

      {isLoading && (
        <div className="backup-loading">
          <Loader2 size={22} className="spin" />
          <span>در حال خواندن وضعیت دیتابیس…</span>
        </div>
      )}
      {error && <p className="error">{(error as Error).message}</p>}

      {status && !status.supported && (
        <div className="backup-toast err">
          <AlertTriangle size={18} />
          <p>{status.message || "بک‌آپ روی این نوع دیتابیس فعال نیست"}</p>
        </div>
      )}

      {status?.supported && (
        <>
          <section className="backup-status-bar" aria-label="وضعیت دیتابیس">
            <div className="backup-status-item">
              <Database size={18} />
              <div>
                <span>
                  {status.dialect === "postgresql" ? "PostgreSQL" : "SQLite"}
                </span>
                <strong dir="ltr">{status.path_name || "—"}</strong>
              </div>
            </div>
            <div className="backup-status-item">
              <Archive size={18} />
              <div>
                <span>حجم فعلی</span>
                <strong>
                  {status.size_bytes != null ? formatBytes(status.size_bytes) : "—"}
                </strong>
              </div>
            </div>
            <div className="backup-status-item">
              <ShieldCheck size={18} />
              <div>
                <span>فرمت / نسخه</span>
                <strong dir="ltr">
                  {(status.format || "—") +
                    (status.app_version ? ` · ${status.app_version}` : "")}
                </strong>
              </div>
            </div>
          </section>

          <section className="backup-panel backup-panel-telegram" aria-label="بک‌آپ تلگرام">
            <div className="backup-tg-head">
              <div className="backup-panel-icon" aria-hidden>
                <Bot size={22} />
              </div>
              <div>
                <h2>بک‌آپ خودکار تلگرام</h2>
                <p>
                  توکن ربات و آیدی عددی خودت را بگذار؛ همین الان یا هر چند دقیقه یک‌بار بک‌آپ کامل
                  (کل دیتابیس، ورکرها و تنظیمات) به همان چت می‌آید.
                </p>
              </div>
            </div>

            <form className="backup-tg-form" onSubmit={onTelegramSave}>
              <div className="backup-tg-fields">
                <div className="field">
                  <label htmlFor="backup-tg-token">توکن ربات تلگرام</label>
                  <input
                    id="backup-tg-token"
                    type="password"
                    dir="ltr"
                    autoComplete="off"
                    spellCheck={false}
                    placeholder={
                      tg?.bot_token_set
                        ? tg.bot_token_masked || "توکن ذخیره شده — برای تغییر بنویس"
                        : "123456789:AA…"
                    }
                    value={tgToken}
                    onChange={(e) => setTgToken(e.target.value)}
                    disabled={tgBusy}
                  />
                  {tg?.bot_token_set ? (
                    <p className="field-hint">
                      توکن فعلی: <span dir="ltr">{tg.bot_token_masked}</span> — خالی بگذار تا عوض نشود
                    </p>
                  ) : (
                    <p className="field-hint">از BotFather کپی کن</p>
                  )}
                </div>

                <div className="field">
                  <label htmlFor="backup-tg-chat">آیدی عددی تلگرام</label>
                  <input
                    id="backup-tg-chat"
                    type="text"
                    inputMode="numeric"
                    dir="ltr"
                    autoComplete="off"
                    placeholder="123456789"
                    value={tgChatId}
                    onChange={(e) => setTgChatId(e.target.value)}
                    disabled={tgBusy}
                  />
                  <p className="field-hint">فقط عدد — نه @username</p>
                </div>

                <div className="field">
                  <label htmlFor="backup-tg-interval">بازه ارسال (دقیقه)</label>
                  <input
                    id="backup-tg-interval"
                    type="number"
                    min={0}
                    max={10080}
                    step={1}
                    dir="ltr"
                    value={tgInterval}
                    onChange={(e) => setTgInterval(e.target.value)}
                    disabled={tgBusy}
                  />
                  <p className="field-hint">
                    مثلاً ۱۸۰ = هر ۳ ساعت · حداقل {toFaDigits(String(tg?.min_interval_min || 30))} · صفر = فقط دستی
                  </p>
                </div>
              </div>

              <label className="backup-tg-enable">
                <input
                  type="checkbox"
                  checked={tgEnabled}
                  onChange={(e) => setTgEnabled(e.target.checked)}
                  disabled={tgBusy || Number(tgInterval) <= 0}
                />
                <span>
                  ارسال خودکار روشن باشد
                  {Number(tgInterval) > 0
                    ? ` (هر ${toFaDigits(String(Math.floor(Number(tgInterval) || 0)))} دقیقه)`
                    : " — اول بازه را بیشتر از صفر بگذار"}
                </span>
              </label>

              <div className="backup-tg-actions">
                <button
                  type="submit"
                  className="btn backup-cta"
                  disabled={tgBusy || (!tgToken.trim() && !tg?.bot_token_set) || !tgChatId.trim()}
                >
                  {saveTelegram.isPending ? (
                    <>
                      <Loader2 size={18} className="spin" />
                      در حال ذخیره…
                    </>
                  ) : (
                    <>
                      <CheckCircle2 size={18} />
                      ذخیره تنظیمات
                    </>
                  )}
                </button>
                <button
                  type="button"
                  className="btn ghost backup-cta"
                  disabled={tgBusy || !tg?.configured}
                  onClick={() => {
                    setMsg(null);
                    testTelegram.mutate();
                  }}
                >
                  {testTelegram.isPending ? (
                    <>
                      <Loader2 size={18} className="spin" />
                      تست…
                    </>
                  ) : (
                    <>
                      <Send size={18} />
                      تست اتصال
                    </>
                  )}
                </button>
                <button
                  type="button"
                  className="btn backup-cta backup-tg-send"
                  disabled={
                    tgBusy ||
                    downloading ||
                    restore.isPending ||
                    !tg?.configured ||
                    !canTestOrSend
                  }
                  onClick={() => {
                    setMsg(null);
                    sendTelegram.mutate();
                  }}
                >
                  {sendTelegram.isPending || tg?.sending || tgSendingLocal ? (
                    <>
                      <Loader2 size={18} className="spin" />
                      در حال ارسال…
                    </>
                  ) : (
                    <>
                      <Clock size={18} />
                      همین الان بک‌آپ کامل بفرست
                    </>
                  )}
                </button>
              </div>

              {sendTelegram.isPending || tgSendingLocal || tg?.sending ? (
                <div className="backup-tg-progress" aria-live="polite">
                  <div className="backup-tg-progress-top">
                    <span>{tgProgressLabel || "در حال ارسال…"}</span>
                    <strong>{toFaDigits(String(Math.max(tgProgressPct, 3)))}٪</strong>
                  </div>
                  <div className="backup-tg-progress-track">
                    <div
                      className="backup-tg-progress-fill"
                      style={{ width: `${Math.max(tgProgressPct, 3)}%` }}
                    />
                  </div>
                  {tg?.progress_part_n && Number(tg.progress_part_n) > 1 ? (
                    <p className="field-hint" style={{ margin: "6px 0 0" }}>
                      بخش {toFaDigits(String(tg.progress_part_i || 0))} از{" "}
                      {toFaDigits(String(tg.progress_part_n))}
                      {" · "}
                      سقف ربات تلگرام حدود {toFaDigits(String(tg.max_file_mb || 49))} مگ
                      است؛ برای بازیابی همهٔ بخش‌ها را با هم انتخاب کنید
                    </p>
                  ) : null}
                </div>
              ) : null}
            </form>

            <div className="backup-tg-meta" aria-live="polite">
              <div>
                <span>وضعیت</span>
                <strong>
                  {!tg?.configured
                    ? "تنظیم نشده"
                    : tg.enabled
                      ? `خودکار · هر ${toFaDigits(String(tg.interval_min || 0))} دقیقه`
                      : "فقط دستی"}
                </strong>
              </div>
              <div>
                <span>آخرین ارسال</span>
                <strong>{formatUtcFa(tg?.last_sent_at)}</strong>
              </div>
              <div>
                <span>آخرین فایل</span>
                <strong dir="ltr" title={tg?.last_filename || undefined}>
                  {tg?.last_filename
                    ? `${tg.last_filename}${
                        tg.last_bytes ? ` · ${formatBytes(tg.last_bytes)}` : ""
                      }`
                    : "—"}
                </strong>
              </div>
              {tg?.last_error ? (
                <div className="backup-tg-error">
                  <span>آخرین خطا</span>
                  <strong>{tg.last_error}</strong>
                </div>
              ) : null}
            </div>
          </section>

          <div className="backup-grid">
            <section className="backup-panel backup-panel-export">
              <div className="backup-panel-icon" aria-hidden>
                <Download size={22} />
              </div>
              <h2>دانلود بک‌آپ کامل</h2>
              <p>
                کل دیتابیس زنده (کاربران، پنل‌ها، گروه‌ها، ورکرها، مصرف، تنظیمات، نود) در یک ZIP —
                برای انتقال کامل پنل به سرور دیگر.
              </p>
              <ul className="backup-checklist">
                <li>کاربران، مصرف و وضعیت محدود/منقضی</li>
                <li>گروه‌ها، پنل‌ها، اکانت‌های ریموت</li>
                <li>ورکرها، ادمین، تنظیمات، قالب‌ها، API Key</li>
                <li>نود آسترا / آنالیتیکس در صورت وجود</li>
              </ul>
              <button
                type="button"
                className="btn backup-cta"
                onClick={() => void downloadBackup()}
                disabled={downloading || restore.isPending}
              >
                {downloading ? (
                  <>
                    <Loader2 size={18} className="spin" />
                    در حال آماده‌سازی…
                  </>
                ) : (
                  <>
                    <Download size={18} />
                    دانلود بک‌آپ کامل
                  </>
                )}
              </button>
            </section>

            <section className="backup-panel backup-panel-import">
              <div className="backup-panel-icon warn" aria-hidden>
                <Upload size={22} />
              </div>
              <h2>بازیابی بک‌آپ</h2>
              <p>
                یک ZIP کامل، یا همهٔ بخش‌های تلگرام (.part01 / .part02 / …) را با هم
                انتخاب کنید — خودش یکی می‌شود و بازیابی می‌کند.
              </p>

              <div className="backup-warn-inline">
                <AlertTriangle size={16} />
                <span>
                  اگر از تلگرام چند تکه آمد، همه را یکجا انتخاب کنید — بعد از بازیابی دوباره
                  وارد شوید
                </span>
              </div>

              <form onSubmit={onRestoreSubmit} className="backup-restore-form">
                <div
                  className={`backup-dropzone${dragOver ? " over" : ""}${
                    files.length ? " has-file" : ""
                  }`}
                  onDragEnter={(e) => {
                    e.preventDefault();
                    setDragOver(true);
                  }}
                  onDragOver={(e) => {
                    e.preventDefault();
                    setDragOver(true);
                  }}
                  onDragLeave={(e) => {
                    e.preventDefault();
                    setDragOver(false);
                  }}
                  onDrop={(e) => {
                    e.preventDefault();
                    setDragOver(false);
                    pickFiles(e.dataTransfer.files);
                    if (fileRef.current) fileRef.current.value = "";
                  }}
                  onClick={() => fileRef.current?.click()}
                  role="button"
                  tabIndex={0}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" || e.key === " ") {
                      e.preventDefault();
                      fileRef.current?.click();
                    }
                  }}
                >
                  <input
                    ref={fileRef}
                    type="file"
                    accept=".zip,application/zip"
                    multiple
                    className="backup-file-input"
                    onChange={(e) => pickFiles(e.target.files)}
                  />
                  {files.length > 0 ? (
                    <div className="backup-file-chip backup-file-chip-multi">
                      <FileArchive size={28} />
                      <div className="backup-file-meta">
                        <strong dir="ltr" title={files.map((f) => f.name).join(", ")}>
                          {files.length === 1
                            ? files[0].name
                            : `${files.length} فایل · ${files
                                .map((f) => f.name)
                                .join(" + ")}`}
                        </strong>
                        <span>
                          {formatBytes(filesTotalBytes)}
                          {files.length > 1
                            ? ` · ${toFaDigits(String(files.length))} بخش`
                            : ""}
                        </span>
                      </div>
                      <button
                        type="button"
                        className="btn ghost sm"
                        onClick={(e) => {
                          e.stopPropagation();
                          pickFiles(null);
                          if (fileRef.current) fileRef.current.value = "";
                        }}
                      >
                        تغییر
                      </button>
                    </div>
                  ) : (
                    <div className="backup-drop-hint">
                      <Upload size={28} strokeWidth={1.6} />
                      <strong>فایل(ها) را بکشید و رها کنید</strong>
                      <span>یک ZIP کامل یا همهٔ .partهای تلگرام با هم</span>
                      {status.max_upload_bytes ? (
                        <span className="backup-drop-limit">
                          حداکثر {formatBytes(status.max_upload_bytes)}
                        </span>
                      ) : null}
                    </div>
                  )}
                </div>

                <div className="field backup-confirm-field">
                  <label>
                    برای تأیید بنویسید <code>بازیابی</code>
                  </label>
                  <input
                    value={confirmText}
                    onChange={(e) => setConfirmText(e.target.value)}
                    placeholder="بازیابی"
                    autoComplete="off"
                    disabled={restore.isPending}
                    className={confirmOk ? "is-ok" : undefined}
                  />
                </div>

                <button type="submit" className="btn danger backup-cta" disabled={!canRestore}>
                  {restore.isPending ? (
                    <>
                      <Loader2 size={18} className="spin" />
                      در حال بازیابی…
                    </>
                  ) : (
                    <>
                      <Upload size={18} />
                      بازیابی و جایگزینی دیتابیس
                    </>
                  )}
                </button>
              </form>
            </section>
          </div>
        </>
      )}
    </div>
  );
}
