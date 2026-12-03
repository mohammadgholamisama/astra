import { useEffect, useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ExternalLink, RotateCcw, Save, Search } from "lucide-react";
import { ApiError, api } from "../lib/api";
import { toFaDigits } from "../lib/format";

type DocsRoute = {
  key: string;
  method: string;
  path: string;
  summary: string;
  explain?: string;
  description?: string;
  where?: string;
  category?: string;
  tags: string[];
  default: boolean;
  enabled: boolean;
};

type DocsAccess = {
  routes: DocsRoute[];
  enabled_keys: string[];
  defaults: string[];
  docs_url: string;
  note: string;
};

const METHOD_CLASS: Record<string, string> = {
  GET: "docs-method get",
  POST: "docs-method post",
  PUT: "docs-method put",
  PATCH: "docs-method patch",
  DELETE: "docs-method delete",
};

function docsHref(): string {
  const base = (import.meta.env.VITE_API_BASE || "").replace(/\/$/, "");
  return base ? `${base}/docs` : "/docs";
}

function routeExplain(r: DocsRoute): string {
  const e = (r.explain || "").trim();
  if (e) return e;
  const d = (r.description || "")
    .replace(/\*\*/g, "")
    .replace(/`([^`]+)`/g, "$1")
    .replace(/\s+/g, " ")
    .trim();
  const m = d.match(/عملکرد دقیق:\s*(.+?)(?:نتیجه\s*\/\s*اثر:|$)/);
  if (m?.[1]) return m[1].trim();
  return (r.summary || "").trim();
}

export default function DocsAccessPage() {
  const qc = useQueryClient();
  const [q, setQ] = useState("");
  const [category, setCategory] = useState("all");
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null);
  const [dirty, setDirty] = useState(false);

  const query = useQuery({
    queryKey: ["docs-access"],
    queryFn: () => api<DocsAccess>("/api/admin/docs-access"),
  });

  useEffect(() => {
    if (!query.data || dirty) return;
    setSelected(new Set(query.data.enabled_keys));
  }, [query.data, dirty]);

  const categories = useMemo(() => {
    const s = new Set<string>();
    for (const r of query.data?.routes || []) {
      if (r.category) s.add(r.category);
    }
    return Array.from(s);
  }, [query.data]);

  const filtered = useMemo(() => {
    const needle = q.trim().toLowerCase();
    return (query.data?.routes || []).filter((r) => {
      if (category !== "all" && r.category !== category) return false;
      if (!needle) return true;
      const hay = [
        r.method,
        r.path,
        r.summary,
        r.explain || "",
        r.description || "",
        r.category || "",
      ]
        .join(" ")
        .toLowerCase();
      return hay.includes(needle);
    });
  }, [query.data, q, category]);

  const grouped = useMemo(() => {
    const map = new Map<string, DocsRoute[]>();
    for (const r of filtered) {
      const cat = r.category || "سایر";
      const list = map.get(cat) || [];
      list.push(r);
      map.set(cat, list);
    }
    return Array.from(map.entries());
  }, [filtered]);

  const save = useMutation({
    mutationFn: (keys: string[]) =>
      api<DocsAccess>("/api/admin/docs-access", {
        method: "PUT",
        body: JSON.stringify({ enabled_keys: keys }),
      }),
    onSuccess: (data) => {
      qc.setQueryData(["docs-access"], data);
      setSelected(new Set(data.enabled_keys));
      setDirty(false);
      setMsg({
        ok: true,
        text: `ذخیره شد — ${toFaDigits(data.enabled_keys.length)} API در docs نمایش داده می‌شود`,
      });
    },
    onError: (e: unknown) => {
      setMsg({
        ok: false,
        text: e instanceof ApiError ? e.message : "ذخیره ناموفق بود",
      });
    },
  });

  const resetDefaults = useMutation({
    mutationFn: () =>
      api<DocsAccess>("/api/admin/docs-access/reset-defaults", {
        method: "POST",
        body: "{}",
      }),
    onSuccess: (data) => {
      qc.setQueryData(["docs-access"], data);
      setSelected(new Set(data.enabled_keys));
      setDirty(false);
      setMsg({ ok: true, text: "پیش‌فرض امن اعمال شد" });
    },
    onError: (e: unknown) => {
      setMsg({
        ok: false,
        text: e instanceof ApiError ? e.message : "بازنشانی ناموفق",
      });
    },
  });

  function toggle(key: string) {
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
    setDirty(true);
    setMsg(null);
  }

  const enabledCount = selected.size;
  const totalCount = query.data?.routes.length || 0;

  return (
    <div className="page docs-access-page">
      <header className="page-head">
        <div>
          <h1>دسترسی مستندات API</h1>
          <p className="muted">
            API روشن‌شده در{" "}
            <a href={docsHref()} target="_blank" rel="noopener noreferrer">
              /docs
            </a>{" "}
            دیده می‌شود و با کلید API کار می‌کند. خاموش‌ها مخفی و مسدودند. ورود پنل
            به همه دسترسی دارد.
          </p>
        </div>
        <div className="toolbar">
          <a
            className="btn ghost"
            href={docsHref()}
            target="_blank"
            rel="noopener noreferrer"
          >
            <ExternalLink size={16} />
            docs
          </a>
          <button
            type="button"
            className="btn ghost"
            disabled={resetDefaults.isPending || save.isPending}
            onClick={() => resetDefaults.mutate()}
          >
            <RotateCcw size={16} />
            پیش‌فرض امن
          </button>
          <button
            type="button"
            className="btn toolbar-primary"
            disabled={!dirty || save.isPending}
            onClick={() => save.mutate(Array.from(selected))}
          >
            <Save size={16} />
            {save.isPending ? "…" : "ذخیره"}
          </button>
        </div>
      </header>

      {msg ? (
        <div className={`admin-toast ${msg.ok ? "ok" : "err"}`}>{msg.text}</div>
      ) : null}

      <div className="docs-access-bar">
        <label className="docs-access-search">
          <Search size={16} aria-hidden />
          <input
            value={q}
            onChange={(e) => setQ(e.target.value)}
            placeholder="جستجو…"
            aria-label="جستجو"
          />
        </label>
        <select
          className="docs-access-select"
          value={category}
          onChange={(e) => setCategory(e.target.value)}
          aria-label="دسته"
        >
          <option value="all">همه دسته‌ها</option>
          {categories.map((c) => (
            <option key={c} value={c}>
              {c}
            </option>
          ))}
        </select>
        <span className="docs-access-count muted">
          فعال {toFaDigits(enabledCount)} / {toFaDigits(totalCount)}
          {dirty ? " · ذخیره نشده" : ""}
        </span>
      </div>

      {query.isLoading ? (
        <p className="muted">در حال بارگذاری…</p>
      ) : query.isError ? (
        <p className="muted">
          {query.error instanceof ApiError
            ? query.error.message
            : "خطا در دریافت لیست"}
        </p>
      ) : grouped.length === 0 ? (
        <p className="muted">موردی نیست</p>
      ) : (
        <div className="docs-access-groups">
          {grouped.map(([cat, routes]) => (
            <section key={cat} className="docs-access-group">
              <h2 className="docs-access-group-title">{cat}</h2>
              <div className="docs-access-list">
                {routes.map((r) => {
                  const on = selected.has(r.key);
                  return (
                    <label
                      key={r.key}
                      className={`docs-access-row${on ? " on" : ""}`}
                    >
                      <input
                        type="checkbox"
                        checked={on}
                        onChange={() => toggle(r.key)}
                      />
                      <span className={METHOD_CLASS[r.method] || "docs-method"}>
                        {r.method}
                      </span>
                      <div className="docs-access-row-text">
                        <div className="docs-access-row-head">
                          <strong>{r.summary}</strong>
                          <code dir="ltr">{r.path}</code>
                          {r.default ? (
                            <span className="docs-access-badge">پیش‌فرض</span>
                          ) : null}
                        </div>
                        <p className="docs-access-explain">{routeExplain(r)}</p>
                      </div>
                    </label>
                  );
                })}
              </div>
            </section>
          ))}
        </div>
      )}
    </div>
  );
}
