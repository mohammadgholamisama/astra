import { FormEvent, useEffect, useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Copy, KeyRound, Plus, Search, Shield, Trash2 } from "lucide-react";
import { ApiError, api } from "../lib/api";
import { toFaDigits } from "../lib/format";

export type ApiKey = {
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
};

type ScopeOption = {
  key: string;
  method: string;
  path: string;
  summary: string;
  explain: string;
  category: string;
  risk: string;
  default: boolean;
  docs_enabled: boolean;
};

type ScopeCatalog = {
  routes: ScopeOption[];
  defaults: string[];
  docs_enabled_keys: string[];
  note: string;
};

const METHOD_CLASS: Record<string, string> = {
  GET: "docs-method get",
  POST: "docs-method post",
  PUT: "docs-method put",
  PATCH: "docs-method patch",
  DELETE: "docs-method delete",
};

const RISK_LABEL: Record<string, string> = {
  read: "خواندن",
  write: "نوشتن",
  danger: "حساس",
};

function formatWhen(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return toFaDigits(
    d.toLocaleString("fa-IR", {
      year: "numeric",
      month: "short",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
    })
  );
}

function scopeLabel(mode?: string, count?: number): string {
  const n = toFaDigits(count ?? 0);
  if (mode === "inherit_docs") return `میراث امن (${n})`;
  if (mode === "defaults") return `پیش‌فرض فروشگاه (${n})`;
  if (mode === "empty") return "بدون دسترسی";
  return `${n} API`;
}

function defaultScopeSet(catalog: ScopeCatalog): Set<string> {
  const keys = new Set(catalog.routes.map((r) => r.key));
  return new Set(catalog.defaults.filter((k) => keys.has(k)));
}

export default function ApiKeysPage() {
  const qc = useQueryClient();
  const [keyOpen, setKeyOpen] = useState(false);
  const [keyName, setKeyName] = useState("");
  const [keyNote, setKeyNote] = useState("");
  const [createScopes, setCreateScopes] = useState<Set<string>>(new Set());
  const [createScopesInited, setCreateScopesInited] = useState(false);
  const [createdKey, setCreatedKey] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);
  const [confirmKey, setConfirmKey] = useState<ApiKey | null>(null);
  const [editKey, setEditKey] = useState<ApiKey | null>(null);
  const [editScopes, setEditScopes] = useState<Set<string>>(new Set());
  const [scopeQ, setScopeQ] = useState("");
  const [scopeCat, setScopeCat] = useState("all");
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null);

  const { data: apiKeys = [], isLoading } = useQuery({
    queryKey: ["api-keys"],
    queryFn: () => api<ApiKey[]>("/api/admin/api-keys"),
  });

  const catalogQuery = useQuery({
    queryKey: ["api-keys-scope-catalog"],
    queryFn: () => api<ScopeCatalog>("/api/admin/api-keys/scope-catalog"),
  });

  const catalog = catalogQuery.data;
  const catalogRoutes = catalog?.routes || [];

  useEffect(() => {
    if (!catalog || createScopesInited) return;
    setCreateScopes(defaultScopeSet(catalog));
    setCreateScopesInited(true);
  }, [catalog, createScopesInited]);

  const activeCount = useMemo(
    () => apiKeys.filter((k) => k.is_active).length,
    [apiKeys]
  );

  const categories = useMemo(() => {
    const s = new Set<string>();
    for (const r of catalogRoutes) s.add(r.category || "سایر");
    return Array.from(s);
  }, [catalogRoutes]);

  const filteredCatalog = useMemo(() => {
    const needle = scopeQ.trim().toLowerCase();
    return catalogRoutes.filter((r) => {
      if (scopeCat !== "all" && r.category !== scopeCat) return false;
      if (!needle) return true;
      const hay = [r.method, r.path, r.summary, r.explain, r.category, r.key]
        .join(" ")
        .toLowerCase();
      return hay.includes(needle);
    });
  }, [catalogRoutes, scopeQ, scopeCat]);

  const groupedCatalog = useMemo(() => {
    const map = new Map<string, ScopeOption[]>();
    for (const r of filteredCatalog) {
      const cat = r.category || "سایر";
      const list = map.get(cat) || [];
      list.push(r);
      map.set(cat, list);
    }
    return Array.from(map.entries());
  }, [filteredCatalog]);

  const createKey = useMutation({
    mutationFn: () =>
      api<ApiKey>("/api/admin/api-keys", {
        method: "POST",
        body: JSON.stringify({
          name: keyName.trim(),
          note: keyNote.trim() || null,
          allowed_routes: Array.from(createScopes),
        }),
      }),
    onSuccess: (res) => {
      qc.invalidateQueries({ queryKey: ["api-keys"] });
      qc.invalidateQueries({ queryKey: ["api-keys-scope-catalog"] });
      qc.invalidateQueries({ queryKey: ["docs-access"] });
      setCreatedKey(res.key || null);
      setKeyName("");
      setKeyNote("");
      setKeyOpen(false);
      setCopied(false);
      if (catalog) setCreateScopes(defaultScopeSet(catalog));
      setMsg({ ok: true, text: "کلید ساخته شد — یک‌بار نمایش داده می‌شود" });
    },
    onError: (e: unknown) => {
      setMsg({
        ok: false,
        text: e instanceof ApiError ? e.message : "ساخت کلید ناموفق بود",
      });
    },
  });

  const updateKey = useMutation({
    mutationFn: (payload: { id: number; allowed_routes: string[] }) =>
      api<ApiKey>(`/api/admin/api-keys/${payload.id}`, {
        method: "PUT",
        body: JSON.stringify({ allowed_routes: payload.allowed_routes }),
      }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["api-keys"] });
      qc.invalidateQueries({ queryKey: ["api-keys-scope-catalog"] });
      qc.invalidateQueries({ queryKey: ["docs-access"] });
      setEditKey(null);
      setMsg({ ok: true, text: "دسترسی‌های کلید ذخیره شد" });
    },
    onError: (e: unknown) => {
      setMsg({
        ok: false,
        text: e instanceof ApiError ? e.message : "ذخیره دسترسی ناموفق بود",
      });
    },
  });

  const removeKey = useMutation({
    mutationFn: (id: number) => api(`/api/admin/api-keys/${id}`, { method: "DELETE" }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["api-keys"] });
      setConfirmKey(null);
      setMsg({ ok: true, text: "کلید حذف شد" });
    },
    onError: (e: unknown) => {
      setMsg({
        ok: false,
        text: e instanceof ApiError ? e.message : "حذف ناموفق بود",
      });
    },
  });

  async function copyCreated() {
    if (!createdKey) return;
    try {
      await navigator.clipboard.writeText(createdKey);
      setCopied(true);
    } catch {
      setCopied(false);
    }
  }

  function openEdit(k: ApiKey) {
    setEditKey(k);
    setScopeQ("");
    setScopeCat("all");
    setMsg(null);
    if (k.allowed_routes == null && catalog) {
      // Legacy inherit → start from curated eligible ∩ docs (not full admin dump)
      setEditScopes(
        new Set(
          catalog.routes
            .filter((r) => catalog.docs_enabled_keys.includes(r.key))
            .map((r) => r.key)
        )
      );
    } else {
      setEditScopes(new Set(k.allowed_routes || []));
    }
  }

  function toggleScope(set: Set<string>, key: string, setter: (s: Set<string>) => void) {
    const next = new Set(set);
    if (next.has(key)) next.delete(key);
    else next.add(key);
    setter(next);
  }

  function applyPreset(
    kind: "defaults" | "all" | "read" | "none",
    setter: (s: Set<string>) => void
  ) {
    if (!catalog) return;
    if (kind === "none") {
      setter(new Set());
      return;
    }
    if (kind === "defaults") {
      setter(defaultScopeSet(catalog));
      return;
    }
    if (kind === "all") {
      setter(new Set(catalog.routes.map((r) => r.key)));
      return;
    }
    setter(
      new Set(
        catalog.routes.filter((r) => r.risk === "read" || r.method === "GET").map((r) => r.key)
      )
    );
  }

  function ScopePicker({
    selected,
    onToggle,
    onPreset,
  }: {
    selected: Set<string>;
    onToggle: (key: string) => void;
    onPreset: (kind: "defaults" | "all" | "read" | "none") => void;
  }) {
    return (
      <div className="api-keys-scope">
        <p className="muted api-keys-scope-hint">
          {catalog?.note ||
            "هر تیک یک API مشخص است (متد + مسیر). فقط همین لیست به توکن داده می‌شود."}
        </p>
        <div className="api-keys-scope-presets">
          <button type="button" className="btn ghost sm" onClick={() => onPreset("defaults")}>
            پیش‌فرض فروشگاه/ربات
          </button>
          <button type="button" className="btn ghost sm" onClick={() => onPreset("read")}>
            فقط خواندن
          </button>
          <button type="button" className="btn ghost sm" onClick={() => onPreset("all")}>
            همهٔ لیست
          </button>
          <button type="button" className="btn ghost sm" onClick={() => onPreset("none")}>
            هیچ‌کدام
          </button>
          <span className="muted">{toFaDigits(selected.size)} انتخاب‌شده</span>
        </div>
        <div className="docs-access-bar api-keys-scope-bar">
          <label className="docs-access-search">
            <Search size={16} aria-hidden />
            <input
              type="search"
              aria-label="جستجوی دسترسی‌های API"
              value={scopeQ}
              onChange={(e) => setScopeQ(e.target.value)}
              placeholder="جستجو با نام فارسی، مسیر یا متد…"
            />
          </label>
          <select
            className="docs-access-select"
            aria-label="فیلتر بخش‌های API"
            value={scopeCat}
            onChange={(e) => setScopeCat(e.target.value)}
          >
            <option value="all">همه بخش‌ها</option>
            {categories.map((c) => (
              <option key={c} value={c}>
                {c}
              </option>
            ))}
          </select>
        </div>
        {catalogQuery.isLoading ? (
          <p className="muted">بارگذاری لیست API…</p>
        ) : groupedCatalog.length === 0 ? (
          <p className="muted">موردی در لیست پیدا نشد.</p>
        ) : (
          <div className="docs-access-groups api-keys-scope-groups">
            {groupedCatalog.map(([cat, rows]) => (
              <div key={cat}>
                <h4 className="docs-access-group-title">{cat}</h4>
                <div className="docs-access-list">
                  {rows.map((r) => {
                    const on = selected.has(r.key);
                    const risk = RISK_LABEL[r.risk] || r.risk;
                    return (
                      <label
                        key={r.key}
                        className={`docs-access-row api-keys-scope-row${on ? " on" : ""}${
                          r.risk === "danger" ? " risk-danger" : ""
                        }`}
                      >
                        <input
                          type="checkbox"
                          checked={on}
                          onChange={() => onToggle(r.key)}
                        />
                        <span className={METHOD_CLASS[r.method] || "docs-method"}>
                          {r.method}
                        </span>
                        <div className="docs-access-row-text">
                          <div className="docs-access-row-head">
                            <strong>{r.summary}</strong>
                            <span className={`badge muted api-keys-risk risk-${r.risk}`}>
                              {risk}
                            </span>
                            <code dir="ltr">{r.key}</code>
                          </div>
                          {r.explain ? (
                            <p className="docs-access-explain">{r.explain}</p>
                          ) : null}
                        </div>
                      </label>
                    );
                  })}
                </div>
              </div>
            ))}
          </div>
        )}
      </div>
    );
  }

  return (
    <div className="page api-keys-page">
      <header className="page-head">
        <div>
          <h1>کلیدهای API</h1>
          <p className="muted">
            برای هر کلید دقیقاً مشخص کنید کدام APIها مجازند. فقط لیست فروشگاه/ربات
            اینجا هست؛ مسیرهای پنل، تنظیمات، کلیدها و بک‌آپ برای توکن همیشه مسدودند.
            سقف docs هم در{" "}
            <Link to="/docs-access">دسترسی مستندات API</Link> هم‌تراز می‌شود.
          </p>
        </div>
        <div className="toolbar">
          <span className="muted api-keys-count">
            {toFaDigits(apiKeys.length)} کلید · {toFaDigits(activeCount)} فعال
          </span>
          <button
            type="button"
            className="btn toolbar-primary"
            onClick={() => {
              setKeyOpen(true);
              setMsg(null);
              setScopeQ("");
              setScopeCat("all");
              if (catalog) setCreateScopes(defaultScopeSet(catalog));
            }}
          >
            <Plus size={16} />
            ساخت کلید
          </button>
        </div>
      </header>

      {msg ? (
        <div className={`admin-toast ${msg.ok ? "ok" : "err"}`}>{msg.text}</div>
      ) : null}

      {createdKey ? (
        <div className="admin-toast ok api-keys-reveal">
          <div className="api-keys-reveal-body">
            <strong>کلید را همین الان کپی کنید — دوباره نشان داده نمی‌شود</strong>
            <code dir="ltr" className="api-keys-reveal-value">
              {createdKey}
            </code>
          </div>
          <button type="button" className="btn ghost sm" onClick={() => void copyCreated()}>
            <Copy size={14} />
            {copied ? "کپی شد" : "کپی"}
          </button>
        </div>
      ) : null}

      <section className="api-keys-panel">
        {isLoading ? (
          <p className="muted">در حال بارگذاری…</p>
        ) : apiKeys.length === 0 ? (
          <div className="api-keys-empty">
            <KeyRound size={28} aria-hidden />
            <p>هنوز کلیدی ساخته نشده</p>
            <button type="button" className="btn" onClick={() => setKeyOpen(true)}>
              <Plus size={16} />
              اولین کلید
            </button>
          </div>
        ) : (
          <div className="api-keys-list">
            {apiKeys.map((k) => (
              <article key={k.id} className="api-keys-row">
                <div className="api-keys-row-main">
                  <div className="api-keys-row-title">
                    <b>{k.name}</b>
                    <span className={`badge ${k.is_active ? "ok" : "err"}`}>
                      {k.is_active ? "فعال" : "غیرفعال"}
                    </span>
                    <span className="badge muted">
                      {scopeLabel(k.scope_mode, k.scope_count)}
                    </span>
                  </div>
                  {k.note ? <p className="api-keys-note">{k.note}</p> : null}
                  <div className="api-keys-meta">
                    <span className="badge muted" dir="ltr">
                      {k.key_prefix}…
                    </span>
                    <span className="muted">ساخته‌شده: {formatWhen(k.created_at)}</span>
                    <span className="muted">
                      انقضا: {k.expires_at ? formatWhen(k.expires_at) : "ندارد"}
                    </span>
                  </div>
                </div>
                <div className="api-keys-row-actions">
                  <button
                    type="button"
                    className="btn ghost sm"
                    onClick={() => openEdit(k)}
                  >
                    <Shield size={14} />
                    دسترسی‌ها
                  </button>
                  <button
                    type="button"
                    className="btn danger sm"
                    onClick={() => {
                      setConfirmKey(k);
                      setMsg(null);
                    }}
                  >
                    <Trash2 size={14} />
                    حذف
                  </button>
                </div>
              </article>
            ))}
          </div>
        )}
      </section>

      {keyOpen ? (
        <div
          className="modal-backdrop"
          onClick={() => !createKey.isPending && setKeyOpen(false)}
        >
          <div
            className="modal modal-lg api-keys-modal"
            onClick={(e) => e.stopPropagation()}
          >
            <header className="modal-head">
              <div>
                <h3>ساخت کلید API</h3>
                <p className="modal-sub">
                  نام + دسترسی‌ها را مشخص کنید. کلید فقط یک‌بار نشان داده می‌شود.
                </p>
              </div>
              <button
                type="button"
                className="modal-close"
                onClick={() => setKeyOpen(false)}
                aria-label="بستن"
              >
                ×
              </button>
            </header>
            <form
              onSubmit={(e: FormEvent) => {
                e.preventDefault();
                createKey.mutate();
              }}
            >
              <div className="field">
                <label>نام</label>
                <input
                  required
                  minLength={2}
                  value={keyName}
                  onChange={(e) => setKeyName(e.target.value)}
                  placeholder="مثلاً ربات تلگرام"
                  autoFocus
                />
              </div>
              <div className="field">
                <label>یادداشت (اختیاری)</label>
                <input
                  value={keyNote}
                  onChange={(e) => setKeyNote(e.target.value)}
                  placeholder="مثلاً فقط ساخت/مدیریت کاربر"
                />
              </div>
              <h4 className="api-keys-scope-title">دسترسی‌های مجاز</h4>
              <ScopePicker
                selected={createScopes}
                onToggle={(key) => toggleScope(createScopes, key, setCreateScopes)}
                onPreset={(kind) => applyPreset(kind, setCreateScopes)}
              />
              {createKey.isError ? (
                <p className="error">
                  {(createKey.error as Error).message || "خطا"}
                </p>
              ) : null}
              <footer className="modal-foot">
                <button
                  type="button"
                  className="btn ghost"
                  disabled={createKey.isPending}
                  onClick={() => setKeyOpen(false)}
                >
                  انصراف
                </button>
                <button
                  className="btn"
                  disabled={createKey.isPending || keyName.trim().length < 2}
                >
                  {createKey.isPending ? "…" : "ساخت"}
                </button>
              </footer>
            </form>
          </div>
        </div>
      ) : null}

      {editKey ? (
        <div
          className="modal-backdrop"
          onClick={() => !updateKey.isPending && setEditKey(null)}
        >
          <div
            className="modal modal-lg api-keys-modal"
            onClick={(e) => e.stopPropagation()}
          >
            <header className="modal-head">
              <div>
                <h3>دسترسی‌های «{editKey.name}»</h3>
                <p className="modal-sub">
                  فقط تیک‌خورده‌ها با این کلید قابل فراخوانی‌اند.
                </p>
              </div>
              <button
                type="button"
                className="modal-close"
                onClick={() => setEditKey(null)}
                aria-label="بستن"
              >
                ×
              </button>
            </header>
            <ScopePicker
              selected={editScopes}
              onToggle={(key) => toggleScope(editScopes, key, setEditScopes)}
              onPreset={(kind) => applyPreset(kind, setEditScopes)}
            />
            {updateKey.isError ? (
              <p className="error">{(updateKey.error as Error).message}</p>
            ) : null}
            <footer className="modal-foot">
              <button
                type="button"
                className="btn ghost"
                disabled={updateKey.isPending}
                onClick={() => setEditKey(null)}
              >
                انصراف
              </button>
              <button
                type="button"
                className="btn"
                disabled={updateKey.isPending}
                onClick={() =>
                  updateKey.mutate({
                    id: editKey.id,
                    allowed_routes: Array.from(editScopes),
                  })
                }
              >
                {updateKey.isPending ? "…" : "ذخیره دسترسی‌ها"}
              </button>
            </footer>
          </div>
        </div>
      ) : null}

      {confirmKey ? (
        <div
          className="modal-backdrop"
          onClick={() => !removeKey.isPending && setConfirmKey(null)}
        >
          <div className="modal" onClick={(e) => e.stopPropagation()}>
            <header className="modal-head">
              <div>
                <h3>حذف کلید</h3>
                <p className="modal-sub">«{confirmKey.name}» دیگر کار نمی‌کند</p>
              </div>
              <button
                type="button"
                className="modal-close"
                onClick={() => setConfirmKey(null)}
                aria-label="بستن"
              >
                ×
              </button>
            </header>
            {removeKey.isError ? (
              <p className="error">{(removeKey.error as Error).message}</p>
            ) : null}
            <footer className="modal-foot">
              <button
                type="button"
                className="btn ghost"
                disabled={removeKey.isPending}
                onClick={() => setConfirmKey(null)}
              >
                انصراف
              </button>
              <button
                type="button"
                className="btn danger"
                disabled={removeKey.isPending}
                onClick={() => removeKey.mutate(confirmKey.id)}
              >
                {removeKey.isPending ? "…" : "حذف"}
              </button>
            </footer>
          </div>
        </div>
      ) : null}
    </div>
  );
}
