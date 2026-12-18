import { useRemoteCuts } from "../lib/useRemoteCuts";
import { FormEvent, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  ArrowRightLeft,
  ChevronDown,
  ChevronUp,
  FolderPlus,
  GripVertical,
  Layers,
  ListOrdered,
  Pencil,
  Plus,
  RefreshCw,
  Search,
  Trash2,
  X,
} from "lucide-react";
import { api, Group, GroupCategory, Panel, PanelType } from "../lib/api";
import { toFaDigits } from "../lib/format";

/** Active tab: null = default «همه گروه‌ها» (uncategorized) */
type CatTab = null | number;

type GroupUserCounts = {
  targets: Record<number, number>;
  missing: Record<number, number>;
  categories: Record<number, number>;
  groups: Record<number, number>;
};

function UserCountBadge({ count, failed, scope }: {
  count?: number;
  failed: boolean;
  scope: "category" | "group";
}) {
  const title = failed
    ? "دریافت تعداد کاربران ناموفق بود"
    : count == null
      ? "در حال دریافت تعداد کاربران"
      : scope === "category"
        ? "کاربران یکتای عضو گروه‌های این دسته"
        : "همهٔ کاربران عضو این گروه، از هر دسته";
  const suffix = scope === "category" ? "کاربر" : "عضو";
  const value = failed || count == null ? "—" : `${count.toLocaleString("fa-IR")} ${suffix}`;
  return (
    <span className="groups-user-count" title={title} aria-label={value === "—" ? title : `${title}، ${value}`}>
      {value}
    </span>
  );
}

type PanelAudit = {
  busy?: boolean;
  available: boolean;
  complete: boolean;
  expected: number;
  confirmed: number;
  unconfirmed: number;
  link_ready: number;
};

function GroupCoverage({ group, counts, applied }: {
  group: Group; counts?: GroupUserCounts; applied?: number;
}) {
  const [open, setOpen] = useState(false);
  useEffect(() => {
    if (applied) setOpen(true);
  }, [applied]);
  const target = counts?.targets?.[group.id];
  const missing = counts?.missing?.[group.id];
  const audit = useQuery<{ name: string; data: PanelAudit | null; time: string }[]>({
    queryKey: ["group-audit", group.id, group.panels.map(p => p.panel_id), applied],
    enabled: open && !group.is_disabled,
    refetchInterval: (q) => q.state.data?.some(r => r.data?.busy) ? 15_000 : false,
    retry: false,
    refetchOnWindowFocus: false,
    queryFn: async ({ signal }) => {
      const results: { name: string; data: PanelAudit | null; time: string }[] = [];
      if (applied && Date.now() - applied < 2000) {
        await new Promise(resolve => setTimeout(resolve, 2000));
      }
      for (const p of group.panels) {
        if (signal.aborted) throw new Error("لغو شد");
        const data = await api<PanelAudit>(`/api/group/${group.id}/coverage/${p.panel_id}`, { signal })
          .catch(() => null);
        results.push({ name: p.panel_name || `پنل ${p.panel_id}`, data,
          time: new Date().toLocaleTimeString("fa-IR") });
        if (data?.busy) return results.slice(-1);
      }
      return results;
    },
  });
  const num = (n?: number) => n == null ? "—" : n.toLocaleString("fa-IR");
  if (group.is_disabled) return null;
  return <>
    {group.category_id != null && <>
      <span className="badge muted" title="کاربران ثبت‌شده با این دسته، شامل حساب‌های غیرفعال">
        هدف دسته {num(target)}
      </span>
      <span className={`badge ${missing == null || !target ? "muted" : missing ? "err" : "ok"}`}>
        {missing == null ? "عضویت —" : !target ? "بدون هدف دسته" :
          missing ? `${num(missing)} جا‌مانده` : "عضویت کامل در آسترا · ۰ جا‌مانده"}
      </span>
    </>}
    {group.panels.length > 0 && <button type="button" className="btn ghost small"
      disabled={audit.isFetching} onClick={() => open ? void audit.refetch() : setOpen(true)}>
      {audit.isFetching ? "در حال بررسی پنل‌ها…" : open ? "بررسی دوباره" : "بررسی وجود حساب روی پنل‌ها"}
    </button>}
    {open && !audit.isFetching && <div style={{flexBasis:"100%", fontSize:13, lineHeight:2}}>
      <div>حساب‌های مجاز از نظر زمان و حجم · در پاسارگاد عضویت در گروه‌های مقصد هم بررسی می‌شود</div>
      {audit.isError ? "خطا در بررسی" : audit.data?.map(({name,data,time}, i) =>
        <div key={i}><b dir="auto">{name}</b> · {time} · {" "}
          {!data ? "ارتباط ناموفق" : data.busy ? "اعمال ادامه دارد، بررسی خودکار پس از پایان" : !data.available ? "پنل غیرفعال یا در دسترس نیست" :
            <span className={`badge ${!data.complete || data.unconfirmed || data.link_ready < data.expected ? "err" : data.expected ? "ok" : "muted"}`}>
              {num(data.confirmed)} از {num(data.expected)} تأیید شد
              {data.unconfirmed > 0 && ` · ${num(data.unconfirmed)} تأییدنشده`}
              {` · لینک آماده در آسترا ${num(data.link_ready)}`}
              {!data.complete && " · برداشت ناقص"}
            </span>}
        </div>)}
    </div>}
  </>;
}

type InboundInfo = {
  id: number;
  remark: string;
  protocol: string;
  port: number | null;
  enable: boolean;
};

type RemoteGroupInfo = {
  id: number;
  name: string;
  is_disabled: boolean;
};

type MarzProtocolInfo = {
  protocol: string;
  tags: string[];
  inbound_count: number;
  inbounds?: {
    tag: string;
    protocol: string;
    network: string;
    tls: string;
    port: number | string | null;
  }[];
  service_id?: number | null;
  service_name?: string | null;
  is_disabled?: boolean;
};

type PanelPick = {
  panel_id: number;
  inbound_ids: number[];
  group_ids: number[];
  protocols: string[];
  /** Marzban/Rebecca: selected inbound tags per protocol */
  marz_inbounds: Record<string, string[]>;
  /** Optional IP limit for users created on this panel (0 = off) */
  limit_ip: number;
  /** Astra sub usage multiplier for configs from this panel (1 = normal) */
  coefficient: number;
};

type PanelCatalog = {
  loading: boolean;
  error: string;
  inbounds: InboundInfo[];
  groups: RemoteGroupInfo[];
  protocols: MarzProtocolInfo[];
};

const emptyCatalog = (): PanelCatalog => ({
  loading: false,
  error: "",
  inbounds: [],
  groups: [],
  protocols: [],
});

function emptyPick(panelId: number): PanelPick {
  return {
    panel_id: panelId,
    inbound_ids: [],
    group_ids: [],
    protocols: [],
    marz_inbounds: {},
    limit_ip: 0,
    coefficient: 1,
  };
}

/** Parse Astra usage coefficient; accepts 1.33 / 1,33 / فارسی digits. */
function parseCoeff(raw: unknown, fallback = 1): number {
  if (typeof raw === "number") {
    return Number.isFinite(raw) && raw >= 0.01 ? raw : fallback;
  }
  let s = String(raw ?? "").trim();
  s = s
    .replace(/[۰-۹]/g, (d) => "۰۱۲۳۴۵۶۷۸۹".indexOf(d).toString())
    .replace(/[٠-٩]/g, (d) => "٠١٢٣٤٥٦٧٨٩".indexOf(d).toString())
    .replace(/,/g, ".");
  if (!s || s === ".") return fallback;
  const n = Number(s);
  if (!Number.isFinite(n) || n < 0.01) return fallback;
  return n;
}

function formatCoeffInput(c: number): string {
  if (!Number.isFinite(c)) return "1";
  if (c === Math.floor(c)) return String(c);
  return String(Math.round(c * 10000) / 10000);
}

/** Parse optional usage_cost (empty → null; decimals + fa digits OK). */
function parseUsageCost(raw: string): number | null {
  let s = raw.trim();
  if (!s) return null;
  s = s
    .replace(/[۰-۹]/g, (d) => "۰۱۲۳۴۵۶۷۸۹".indexOf(d).toString())
    .replace(/[٠-٩]/g, (d) => "٠١٢٣٤٥٦٧٨٩".indexOf(d).toString())
    .replace(/,/g, ".");
  if (s === "." || s === "-") return null;
  const n = Number(s);
  if (!Number.isFinite(n) || n < 0) {
    throw new Error("هزینه مصرف باید عدد صفر یا بزرگ‌تر باشد (اعشار مجاز)");
  }
  if (n > 1_000_000) {
    throw new Error("هزینه مصرف خیلی بزرگ است");
  }
  return Math.round(n * 10000) / 10000;
}

function formatUsageCostInput(n: number): string {
  if (!Number.isFinite(n)) return "";
  if (n === Math.floor(n)) return String(n);
  return String(Math.round(n * 10000) / 10000);
}

function allMarzInbounds(catalog: MarzProtocolInfo[]): Record<string, string[]> {
  const out: Record<string, string[]> = {};
  for (const p of catalog) {
    out[p.protocol] = [...(p.tags || [])];
  }
  return out;
}

function pickToConfig(pick: PanelPick, type: PanelType): Record<string, unknown> {
  const cfg: Record<string, unknown> = {};
  if (type === "sanaei" && pick.inbound_ids.length) {
    cfg.inbound_ids = pick.inbound_ids;
  }
  if (type === "pasarguard" && pick.group_ids.length) {
    cfg.remote_group_ids = pick.group_ids;
    cfg.group_ids = pick.group_ids;
  }
  if (type === "marzban" && pick.protocols.length) {
    cfg.protocols = pick.protocols;
    const inbounds: Record<string, string[]> = {};
    for (const protocol of pick.protocols) {
      inbounds[protocol] = [...(pick.marz_inbounds[protocol] || [])];
    }
    cfg.inbounds = inbounds;
  }
  if (type === "rebecca" || type === "guard") {
    // Rebecca/Guard: service_id(s) — configs come from that service
    const serviceIds = pick.protocols
      .map((p) => {
        const m = String(p).match(/^service-(\d+)$/i);
        return m ? Number(m[1]) : NaN;
      })
      .filter((n) => !Number.isNaN(n));
    if (serviceIds.length) {
      cfg.service_id = serviceIds[0];
      cfg.service_ids = serviceIds;
      if (type === "guard") cfg.services = serviceIds;
    }
  }
  if (pick.limit_ip > 0) {
    cfg.limit_ip = pick.limit_ip;
  }
  cfg.coefficient = parseCoeff(pick.coefficient, 1);
  return cfg;
}

/** Restore PanelPick from saved GroupPanel.config (edit mode). */
function configToPick(
  panelId: number,
  config: Record<string, unknown> | undefined,
  type: PanelType | string | null | undefined
): PanelPick {
  const pick = emptyPick(panelId);
  const cfg = config || {};
  const asNumList = (v: unknown) =>
    Array.isArray(v) ? v.map((x) => Number(x)).filter((n) => !Number.isNaN(n)) : [];
  const asStrList = (v: unknown) => (Array.isArray(v) ? v.map(String) : []);

  pick.inbound_ids = asNumList(cfg.inbound_ids);
  const remoteGroups = cfg.remote_group_ids;
  pick.group_ids = asNumList(
    Array.isArray(remoteGroups) && remoteGroups.length ? remoteGroups : cfg.group_ids
  );

  if (type === "rebecca" || type === "guard" || cfg.service_id != null) {
    const sid = Number(cfg.service_id);
    if (!Number.isNaN(sid) && sid > 0) {
      pick.protocols = [`service-${sid}`];
    } else {
      const ids = asNumList(cfg.service_ids);
      pick.protocols = ids.map((id) => `service-${id}`);
    }
  } else {
    pick.protocols = asStrList(cfg.protocols);
    const rawIn = cfg.inbounds;
    if (rawIn && typeof rawIn === "object" && !Array.isArray(rawIn)) {
      const map: Record<string, string[]> = {};
      for (const [proto, tags] of Object.entries(rawIn as Record<string, unknown>)) {
        map[proto] = asStrList(tags);
      }
      pick.marz_inbounds = map;
    }
  }

  const lip = Number(cfg.limit_ip);
  pick.limit_ip = !Number.isNaN(lip) && lip > 0 ? lip : 0;
  pick.coefficient = parseCoeff(cfg.coefficient, 1);
  return pick;
}

function inboundLabel(ib: InboundInfo) {
  const title = ib.remark?.trim() || `Inbound #${ib.id}`;
  const meta = [ib.protocol, ib.port != null ? `:${ib.port}` : ""].filter(Boolean).join(" ");
  return meta ? `${title} (${meta})` : title;
}

function mergeIds(prev: number[], next: number[], reseed: boolean): number[] {
  if (reseed) return next;
  // Edit / refresh: keep prior selection, drop ids that no longer exist
  if (!prev.length) return [];
  return prev.filter((id) => next.includes(id));
}

function mergeProtocols(prev: string[], next: string[], reseed: boolean): string[] {
  if (reseed) return next;
  if (!prev.length) return [];
  return prev.filter((p) => next.includes(p));
}

export default function GroupsPage() {
  const qc = useQueryClient();
  const cuts = useRemoteCuts();
  const [searchParams, setSearchParams] = useSearchParams();
  const panelParam = Number(searchParams.get("panel"));
  const panelFilter = Number.isSafeInteger(panelParam) && panelParam > 0 ? panelParam : null;
  const [open, setOpen] = useState(false);
  const [editingId, setEditingId] = useState<number | null>(null);
  const [activeTab, setActiveTab] = useState<CatTab>(null);
  const [search, setSearch] = useState("");
  const [reorderMode, setReorderMode] = useState(false);
  const [reorderIds, setReorderIds] = useState<number[]>([]);
  const [dragOverId, setDragOverId] = useState<number | null>(null);
  const [draggingId, setDraggingId] = useState<number | null>(null);
  const dragGroupId = useRef<number | null>(null);
  const [highlightId, setHighlightId] = useState<number | null>(null);
  const [msg, setMsg] = useState("");
  const deepLinkDone = useRef<string | null>(null);
  const [moveGroup, setMoveGroup] = useState<Group | null>(null);
  const [catModal, setCatModal] = useState<"create" | { edit: GroupCategory } | null>(null);
  const [catName, setCatName] = useState("");
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [configTag, setConfigTag] = useState("");
  /** Draft text for usage_cost input (empty = unset). */
  const [usageCost, setUsageCost] = useState("");
  /** Sub order bucket — never inferred from config names. */
  const [orderKind, setOrderKind] = useState<"direct" | "tunnel" | "gaming" | "other">(
    "other",
  );
  const [picks, setPicks] = useState<PanelPick[]>([]);
  const [catalogs, setCatalogs] = useState<Record<number, PanelCatalog>>({});
  const [confirmGroup, setConfirmGroup] = useState<Group | null>(null);
  /** Draft text while typing coefficient (keeps "1." / "1,33" mid-edit). */
  const [coeffDrafts, setCoeffDrafts] = useState<Record<number, string>>({});
  const loadingRef = useRef<Set<number>>(new Set());
  const attemptedRef = useRef<Set<number>>(new Set());
  const seededRef = useRef<Set<number>>(new Set());
  const isEdit = editingId != null;

  const { data: groups = [], isLoading, isSuccess: groupsReady, isError: groupsFailed, refetch: refetchGroups } = useQuery({
    queryKey: ["groups"],
    queryFn: () => api<Group[]>("/api/groups"),
  });
  const { data: categories = [], isSuccess: categoriesReady } = useQuery({
    queryKey: ["group-categories"],
    queryFn: () => api<GroupCategory[]>("/api/group-categories"),
  });
  const { data: panels = [] } = useQuery({
    queryKey: ["panels"],
    queryFn: () => api<Panel[]>("/api/admin/panels"),
  });

  const userCounts = useQuery({
    queryKey: ["group-user-counts"],
    queryFn: () => api<GroupUserCounts>("/api/group-user-counts"),
    enabled: groupsReady && categoriesReady,
    refetchInterval: 30_000,
  });

  const panelMap = useMemo(() => Object.fromEntries(panels.map((p) => [p.id, p])), [panels]);
  const selectedIds = useMemo(() => new Set(picks.map((p) => p.panel_id)), [picks]);

  const uncategorizedCount = useMemo(
    () => groups.filter((g) => g.category_id == null).length,
    [groups],
  );
  const catNameById = useMemo(
    () => new Map(categories.map((c) => [c.id, c.name])),
    [categories],
  );
  const searchQ = search.trim().toLowerCase();
  const panelGroups = useMemo(
    () => panelFilter == null ? [] : groups.filter((g) =>
      g.panels.some((link) => link.panel_id === panelFilter)),
    [groups, panelFilter],
  );
  const filteredPanelName = panelFilter == null ? "" :
    panelMap[panelFilter]?.name ||
    panelGroups.flatMap((g) => g.panels).find((link) => link.panel_id === panelFilter)?.panel_name ||
    `#${panelFilter}`;
  function clearPanelFilter() {
    const next = new URLSearchParams(searchParams);
    next.delete("panel");
    setSearchParams(next);
    setSearch("");
  }

  const visibleGroups = useMemo(() => {
    const inTab =
      activeTab == null
        ? groups.filter((g) => g.category_id == null)
        : groups.filter((g) => g.category_id === activeTab);
    const pool = panelFilter != null ? panelGroups : searchQ ? groups : inTab;
    const filtered = !searchQ
      ? pool
      : pool.filter((g) => {
          const panelBits = (g.panels || [])
            .map(
              (p) =>
                p.panel_name ||
                panelMap[p.panel_id]?.name ||
                (p.panel_type ? String(p.panel_type) : "") ||
                `#${p.panel_id}`,
            )
            .join(" ");
          const catLabel =
            g.category_id == null
              ? "همه گروه ها همه گروه‌ها بدون دسته"
              : catNameById.get(g.category_id) || "";
          const hay = [
            g.name,
            g.description || "",
            g.config_tag || "",
            g.order_kind || "",
            panelBits,
            catLabel,
            String(g.id),
          ]
            .join(" ")
            .toLowerCase();
          return hay.includes(searchQ);
        });
    return [...filtered].sort((a, b) => {
      const sa = a.sort_order ?? 0;
      const sb = b.sort_order ?? 0;
      if (sa !== sb) return sa - sb;
      return a.id - b.id;
    });
  }, [groups, activeTab, searchQ, panelMap, catNameById, panelFilter, panelGroups]);

  // If active category was deleted, fall back to default tab
  useEffect(() => {
    if (activeTab == null) return;
    if (!categories.some((c) => c.id === activeTab)) setActiveTab(null);
  }, [categories, activeTab]);

  useEffect(() => {
    if (!reorderMode) return;
    setReorderMode(false);
    setReorderIds([]);
    setDragOverId(null);
    setDraggingId(null);
    dragGroupId.current = null;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeTab, panelFilter]);

  function beginReorder() {
    if (searchQ) setSearch("");
    // Full tab list — never the search-filtered subset (that broke save)
    const tabIds = [...groups]
      .filter((g) =>
        activeTab == null ? g.category_id == null : g.category_id === activeTab
      )
      .sort((a, b) => {
        const sa = a.sort_order ?? 0;
        const sb = b.sort_order ?? 0;
        if (sa !== sb) return sa - sb;
        return a.id - b.id;
      })
      .map((g) => g.id);
    setReorderIds(tabIds);
    setReorderMode(true);
    setDragOverId(null);
    setDraggingId(null);
    dragGroupId.current = null;
  }

  function cancelReorder() {
    setReorderMode(false);
    setReorderIds([]);
    setDragOverId(null);
    setDraggingId(null);
    dragGroupId.current = null;
  }

  function moveReorderId(fromId: number, toId: number) {
    if (fromId === toId) return;
    setReorderIds((prev) => {
      const next = [...prev];
      const from = next.indexOf(fromId);
      const to = next.indexOf(toId);
      if (from < 0 || to < 0) return prev;
      next.splice(from, 1);
      next.splice(to, 0, fromId);
      return next;
    });
  }

  function shiftReorderId(id: number, dir: -1 | 1) {
    setReorderIds((prev) => {
      const from = prev.indexOf(id);
      if (from < 0) return prev;
      const to = from + dir;
      if (to < 0 || to >= prev.length) return prev;
      const next = [...prev];
      const [row] = next.splice(from, 1);
      next.splice(to, 0, row);
      return next;
    });
  }

  const reorderGroups = useMemo(() => {
    const byId = new Map(groups.map((g) => [g.id, g]));
    return reorderIds.map((id) => byId.get(id)).filter(Boolean) as Group[];
  }, [groups, reorderIds]);

  const loadCatalog = useCallback(async (panel: Panel, force = false) => {
    if (loadingRef.current.has(panel.id)) return;
    if (!force && attemptedRef.current.has(panel.id)) return;

    loadingRef.current.add(panel.id);
    const firstTime = !seededRef.current.has(panel.id);
    setCatalogs((prev) => ({
      ...prev,
      [panel.id]: {
        ...(prev[panel.id] || emptyCatalog()),
        // Keep prior groups visible while refreshing (avoids empty «در حال دریافت»).
        loading: true,
        error: "",
      },
    }));

    try {
      if (panel.type === "sanaei") {
        const list = await api<InboundInfo[]>(`/api/admin/panels/${panel.id}/inbounds`, {
          timeoutMs: 12_000,
        });
        const ids = list.map((x) => x.id);
        seededRef.current.add(panel.id);
        setCatalogs((prev) => ({
          ...prev,
          [panel.id]: { ...emptyCatalog(), inbounds: list },
        }));
        setPicks((prev) =>
          prev.map((p) =>
            p.panel_id === panel.id
              ? { ...p, inbound_ids: mergeIds(p.inbound_ids, ids, firstTime) }
              : p
          )
        );
      } else if (panel.type === "pasarguard") {
        const list = await api<RemoteGroupInfo[]>(
          `/api/admin/panels/${panel.id}/groups`,
          { timeoutMs: 8_000 }
        );
        const ids = list.map((x) => x.id);
        seededRef.current.add(panel.id);
        setCatalogs((prev) => ({
          ...prev,
          [panel.id]: { ...emptyCatalog(), groups: list },
        }));
        setPicks((prev) =>
          prev.map((p) =>
            p.panel_id === panel.id
              ? { ...p, group_ids: mergeIds(p.group_ids, ids, firstTime) }
              : p
          )
        );
      } else if (panel.type === "marzban") {
        const list = await api<MarzProtocolInfo[]>(
          `/api/admin/panels/${panel.id}/marz-protocols`,
          { timeoutMs: 12_000 }
        );
        const names = list.map((x) => x.protocol);
        seededRef.current.add(panel.id);
        setCatalogs((prev) => ({
          ...prev,
          [panel.id]: { ...emptyCatalog(), protocols: list },
        }));
        const allIb = allMarzInbounds(list);
        setPicks((prev) =>
          prev.map((p) => {
            if (p.panel_id !== panel.id) return p;
            const protocols = mergeProtocols(p.protocols, names, firstTime);
            const marz_inbounds: Record<string, string[]> = {};
            for (const proto of protocols) {
              const avail = allIb[proto] || [];
              if (firstTime || !p.marz_inbounds[proto]?.length) {
                marz_inbounds[proto] = [...avail];
              } else {
                const keep = p.marz_inbounds[proto].filter((t) => avail.includes(t));
                const fresh = avail.filter((t) => !keep.includes(t));
                marz_inbounds[proto] = keep.length ? [...keep, ...fresh] : [...avail];
              }
            }
            return { ...p, protocols, marz_inbounds };
          })
        );
      } else if (panel.type === "rebecca" || panel.type === "guard") {
        const list = await api<MarzProtocolInfo[]>(
          `/api/admin/panels/${panel.id}/marz-protocols`,
          { timeoutMs: 12_000 }
        );
        seededRef.current.add(panel.id);
        setCatalogs((prev) => ({
          ...prev,
          [panel.id]: { ...emptyCatalog(), protocols: list },
        }));
        // Default: first service (or keep prior valid selection). Empty = auto first on create.
        // Guard allows multiple services; Rebecca stays single.
        const multi = panel.type === "guard";
        setPicks((prev) =>
          prev.map((p) => {
            if (p.panel_id !== panel.id) return p;
            const names = list.map((x) => x.protocol);
            let protocols = p.protocols.filter((x) => names.includes(x));
            if (firstTime || !protocols.length) {
              protocols = names.length ? [names[0]] : [];
            } else if (!multi && protocols.length > 1) {
              protocols = [protocols[0]];
            }
            const marz_inbounds: Record<string, string[]> = {};
            for (const proto of protocols) {
              const row = list.find((x) => x.protocol === proto);
              marz_inbounds[proto] = [...(row?.tags || [])];
            }
            return { ...p, protocols, marz_inbounds };
          })
        );
      } else {
        seededRef.current.add(panel.id);
        setCatalogs((prev) => ({
          ...prev,
          [panel.id]: emptyCatalog(),
        }));
      }
    } catch (e) {
      setCatalogs((prev) => ({
        ...prev,
        [panel.id]: {
          ...(prev[panel.id] || emptyCatalog()),
          loading: false,
          error: e instanceof Error ? e.message : "خطا در دریافت لیست",
        },
      }));
    } finally {
      attemptedRef.current.add(panel.id);
      loadingRef.current.delete(panel.id);
    }
  }, []);

  useEffect(() => {
    if (!open) return;
    for (const pick of picks) {
      const panel = panelMap[pick.panel_id];
      if (!panel) continue;
      if (!attemptedRef.current.has(panel.id) && !loadingRef.current.has(panel.id)) {
        void loadCatalog(panel);
      }
    }
  }, [open, picks, panelMap, loadCatalog]);

  // Prefetch PasarGuard group catalogs as soon as panels load — modal reopen is instant.
  useEffect(() => {
    const pg = panels.filter((p) => p.type === "pasarguard" && p.is_active !== false);
    for (const panel of pg.slice(0, 12)) {
      if (!attemptedRef.current.has(panel.id) && !loadingRef.current.has(panel.id)) {
        void loadCatalog(panel);
      }
    }
  }, [panels, loadCatalog]);

  const save = useMutation({
    mutationFn: () => {
      // Finalize any mid-edit coefficient drafts (e.g. "1,33") before payload
      const finalized = picks.map((pick) => {
        const draft = coeffDrafts[pick.panel_id];
        if (draft === undefined) return pick;
        return { ...pick, coefficient: parseCoeff(draft, pick.coefficient) };
      });
      const bodyPanels = finalized.map((pick, i) => {
        const panel = panelMap[pick.panel_id];
        return {
          panel_id: pick.panel_id,
          config: panel ? pickToConfig(pick, panel.type) : {},
          priority: finalized.length - i,
        };
      });
      // PasarGuard without remote groups → create may succeed but sub stays empty.
      for (const pick of finalized) {
        const panel = panelMap[pick.panel_id];
        if (!panel || panel.type !== "pasarguard") continue;
        const cat = catalogs[pick.panel_id];
        // Already-selected ids (from prior save) are enough — don't block on reload.
        if (cat?.loading && !pick.group_ids.length) {
          throw new Error(
            `گروه‌های ریموت پنل «${panel.name}» هنوز لود نشده — چند لحظه صبر کنید و دوباره ذخیره کنید`
          );
        }
        if (!pick.group_ids.length) {
          throw new Error(
            `برای پنل پاسارگاد «${panel.name}» حداقل یک گروه ریموت انتخاب کنید`
          );
        }
      }
      const costNum = parseUsageCost(usageCost);
      const payload: Record<string, unknown> = {
        name,
        description: description || null,
        config_tag: configTag.trim(),
        order_kind: orderKind,
        notices: [] as string[],
        panels: bodyPanels,
      };
      if (editingId != null) {
        if (costNum == null) payload.clear_usage_cost = true;
        else payload.usage_cost = costNum;
        return api<Group>(`/api/group/${editingId}`, {
          method: "PUT",
          body: JSON.stringify(payload),
        });
      }
      if (costNum != null) payload.usage_cost = costNum;
      // New groups land in the active tab (null = «همه گروه‌ها»)
      if (activeTab != null) payload.category_id = activeTab;
      return api<Group>("/api/group", {
        method: "POST",
        body: JSON.stringify(payload),
      });
    },
    onSuccess: (saved) => {
      // Paint list immediately — don't wait for refetch (felt like slow create).
      qc.setQueryData<Group[]>(["groups"], (prev) => {
        const list = prev ? [...prev] : [];
        const idx = list.findIndex((g) => g.id === saved.id);
        if (idx >= 0) list[idx] = saved;
        else list.push(saved);
        return list;
      });
      void qc.invalidateQueries({ queryKey: ["groups"] });
      void qc.invalidateQueries({ queryKey: ["remote-cuts"] });
      void qc.invalidateQueries({ queryKey: ["group-categories"] });
      void qc.invalidateQueries({ queryKey: ["group-user-counts"] });
      resetModal();
    },
  });

  const remove = useMutation({
    mutationFn: (id: number) =>
      // Local wipe is bulk SQL; remotes finish in background. Keep headroom
      // for large membership tables (was 20s — timed out after panel unlink).
      api(`/api/group/${id}`, { method: "DELETE", timeoutMs: 60_000 }),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["groups"] });
      void qc.invalidateQueries({ queryKey: ["remote-cuts"] });
      qc.invalidateQueries({ queryKey: ["group-categories"] });
      void qc.invalidateQueries({ queryKey: ["group-user-counts"] });
      setConfirmGroup(null);
    },
  });

  const moveMut = useMutation({
    mutationFn: ({ id, category_id }: { id: number; category_id: number | null }) =>
      api<Group>(`/api/group/${id}/move`, {
        method: "PUT",
        body: JSON.stringify({ category_id }),
      }),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["groups"] });
      void qc.invalidateQueries({ queryKey: ["remote-cuts"] });
      qc.invalidateQueries({ queryKey: ["group-categories"] });
      void qc.invalidateQueries({ queryKey: ["group-user-counts"] });
      setMoveGroup(null);
    },
  });

  const saveCategory = useMutation({
    mutationFn: async () => {
      const n = catName.trim();
      if (!n) throw new Error("نام دسته را وارد کنید");
      if (catModal === "create") {
        return api<GroupCategory>("/api/group-categories", {
          method: "POST",
          body: JSON.stringify({ name: n }),
        });
      }
      if (catModal && typeof catModal === "object" && "edit" in catModal) {
        return api<GroupCategory>(`/api/group-categories/${catModal.edit.id}`, {
          method: "PUT",
          body: JSON.stringify({ name: n }),
        });
      }
      throw new Error("invalid");
    },
    onSuccess: (cat) => {
      qc.invalidateQueries({ queryKey: ["group-categories"] });
      void qc.invalidateQueries({ queryKey: ["group-user-counts"] });
      setCatModal(null);
      setCatName("");
      if (catModal === "create") setActiveTab(cat.id);
    },
  });

  const deleteCategory = useMutation({
    mutationFn: (id: number) => api(`/api/group-categories/${id}`, { method: "DELETE" }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["group-categories"] });
      void qc.invalidateQueries({ queryKey: ["group-user-counts"] });
      void qc.invalidateQueries({ queryKey: ["groups"] });
      void qc.invalidateQueries({ queryKey: ["remote-cuts"] });
      setActiveTab(null);
      setCatModal(null);
    },
  });

  const resyncCat = useMutation({
    mutationFn: (id: number) =>
      api<{ ok: boolean; detail: string }>(
        `/api/group-categories/${id}/resync-users`,
        { method: "POST" }
      ),
    onSuccess: (res) => {
      window.alert(res.detail || "همگام‌سازی شروع شد");
    },
    onError: (e: unknown) => {
      window.alert(e instanceof Error ? e.message : "همگام‌سازی ناموفق بود");
    },
  });

  const [appliedAt, setAppliedAt] = useState<Record<number, number>>({});
  const [resyncingGroupId, setResyncingGroupId] = useState<number | null>(null);
  const resyncGroup = useMutation({
    mutationFn: (id: number) =>
      api<{ ok: boolean; started?: boolean; detail: string; users?: number }>(
        `/api/group/${id}/resync-users`,
        { method: "POST" }
      ),
    onMutate: (id) => {
      setResyncingGroupId(id);
    },
    onSuccess: (res, id) => {
      setAppliedAt(prev => ({ ...prev, [id]: Date.now() }));
      void userCounts.refetch();
      window.alert(
        (res.detail || "اعمال تغییرات پنل شروع شد") +
          "\n\nپیشرفت زنده در داشبورد:\n" +
          "۱) عضویت همه کاربران دسته\n" +
          "۲) حذف → اضافه → تلاش خطاها\n" +
          "در پایان تعداد اکانت فعال / در انتظار / خطا را می‌بینید"
      );
    },
    onError: (e: unknown) => {
      window.alert(
        e instanceof Error ? e.message : "اعمال تغییرات پنل ناموفق بود"
      );
    },
    onSettled: () => {
      setResyncingGroupId(null);
    },
  });

  const reorderMut = useMutation({
    mutationFn: (group_ids: number[]) =>
      api<Group[]>("/api/groups/reorder", {
        method: "PUT",
        body: JSON.stringify({
          group_ids,
          category_id: activeTab,
        }),
        timeoutMs: 15_000,
      }),
    onSuccess: (rows) => {
      qc.setQueryData<Group[]>(["groups"], (prev) => {
        const byId = new Map(rows.map((g) => [g.id, g]));
        const merged = (prev || []).map((g) => byId.get(g.id) || g);
        for (const g of rows) {
          if (!merged.some((x) => x.id === g.id)) merged.push(g);
        }
        return [...merged].sort((a, b) => {
          const sa = a.sort_order ?? 0;
          const sb = b.sort_order ?? 0;
          if (sa !== sb) return sa - sb;
          return a.id - b.id;
        });
      });
      void qc.invalidateQueries({ queryKey: ["groups"] });
      void qc.invalidateQueries({ queryKey: ["remote-cuts"] });
      setReorderMode(false);
      setReorderIds([]);
      setMsg("ترتیب گروه‌ها ذخیره شد");
    },
    onError: (e: unknown) => {
      setMsg(e instanceof Error ? e.message : "ذخیره ترتیب ناموفق بود");
    },
  });

  function togglePanel(panel: Panel) {
    setPicks((prev) => {
      if (prev.some((p) => p.panel_id === panel.id)) {
        seededRef.current.delete(panel.id);
        attemptedRef.current.delete(panel.id);
        loadingRef.current.delete(panel.id);
        setCatalogs((c) => {
          const next = { ...c };
          delete next[panel.id];
          return next;
        });
        return prev.filter((p) => p.panel_id !== panel.id);
      }
      seededRef.current.delete(panel.id);
      attemptedRef.current.delete(panel.id);
      return [...prev, emptyPick(panel.id)];
    });
  }

  function updatePick(panelId: number, patch: Partial<PanelPick>) {
    setPicks((prev) => prev.map((p) => (p.panel_id === panelId ? { ...p, ...patch } : p)));
  }

  function toggleInbound(panelId: number, id: number) {
    setPicks((prev) =>
      prev.map((p) => {
        if (p.panel_id !== panelId) return p;
        const on = p.inbound_ids.includes(id);
        return {
          ...p,
          inbound_ids: on ? p.inbound_ids.filter((x) => x !== id) : [...p.inbound_ids, id],
        };
      })
    );
  }

  function toggleGroupId(panelId: number, id: number) {
    setPicks((prev) =>
      prev.map((p) => {
        if (p.panel_id !== panelId) return p;
        const on = p.group_ids.includes(id);
        return {
          ...p,
          group_ids: on ? p.group_ids.filter((x) => x !== id) : [...p.group_ids, id],
        };
      })
    );
  }

  function toggleProtocol(panelId: number, protocol: string, allTags: string[]) {
    setPicks((prev) =>
      prev.map((p) => {
        if (p.panel_id !== panelId) return p;
        const on = p.protocols.includes(protocol);
        if (on) {
          const marz_inbounds = { ...p.marz_inbounds };
          delete marz_inbounds[protocol];
          return {
            ...p,
            protocols: p.protocols.filter((x) => x !== protocol),
            marz_inbounds,
          };
        }
        return {
          ...p,
          protocols: [...p.protocols, protocol],
          marz_inbounds: { ...p.marz_inbounds, [protocol]: [...allTags] },
        };
      })
    );
  }

  function toggleMarzTag(panelId: number, protocol: string, tag: string) {
    setPicks((prev) =>
      prev.map((p) => {
        if (p.panel_id !== panelId) return p;
        const current = p.marz_inbounds[protocol] || [];
        const on = current.includes(tag);
        const nextTags = on ? current.filter((t) => t !== tag) : [...current, tag];
        const marz_inbounds = { ...p.marz_inbounds, [protocol]: nextTags };
        let protocols = p.protocols;
        if (!protocols.includes(protocol)) {
          protocols = [...protocols, protocol];
        }
        return { ...p, protocols, marz_inbounds };
      })
    );
  }

  function selectAll(panel: Panel) {
    const cat = catalogs[panel.id];
    if (!cat) return;
    if (panel.type === "sanaei") {
      updatePick(panel.id, { inbound_ids: cat.inbounds.map((x) => x.id) });
    } else if (panel.type === "pasarguard") {
      updatePick(panel.id, { group_ids: cat.groups.map((x) => x.id) });
    } else if (panel.type === "marzban") {
      updatePick(panel.id, {
        protocols: cat.protocols.map((x) => x.protocol),
        marz_inbounds: allMarzInbounds(cat.protocols),
      });
    } else if (panel.type === "rebecca") {
      const first = cat.protocols[0];
      if (!first) {
        updatePick(panel.id, { protocols: [], marz_inbounds: {} });
      } else {
        updatePick(panel.id, {
          protocols: [first.protocol],
          marz_inbounds: { [first.protocol]: [...(first.tags || [])] },
        });
      }
    } else if (panel.type === "guard") {
      updatePick(panel.id, {
        protocols: cat.protocols.map((x) => x.protocol),
        marz_inbounds: Object.fromEntries(
          cat.protocols.map((x) => [x.protocol, [...(x.tags || [])]])
        ),
      });
    }
  }

  function clearAll(panel: Panel) {
    if (panel.type === "sanaei") updatePick(panel.id, { inbound_ids: [] });
    else if (panel.type === "pasarguard") updatePick(panel.id, { group_ids: [] });
    else if (panel.type === "marzban" || panel.type === "rebecca" || panel.type === "guard") {
      updatePick(panel.id, { protocols: [], marz_inbounds: {} });
    }
  }

  function onSubmit(e: FormEvent) {
    e.preventDefault();
    if (!picks.length) return;
    save.mutate();
  }

  function resetModal() {
    setOpen(false);
    setEditingId(null);
    setName("");
    setDescription("");
    setConfigTag("");
    setUsageCost("");
    setOrderKind("other");
    setPicks([]);
    setCatalogs({});
    setCoeffDrafts({});
    seededRef.current = new Set();
    attemptedRef.current = new Set();
    loadingRef.current = new Set();
  }

  function openCreate() {
    resetModal();
    setOpen(true);
  }

  function openEdit(group: Group) {
    setEditingId(group.id);
    setName(group.name);
    setDescription(group.description || "");
    setConfigTag((group.config_tag || "").trim());
    setUsageCost(
      group.usage_cost != null && Number.isFinite(group.usage_cost)
        ? String(group.usage_cost)
        : ""
    );
    const ok = String(group.order_kind || "other").toLowerCase();
    setOrderKind(
      ok === "direct" || ok === "tunnel" || ok === "gaming" || ok === "other"
        ? ok
        : "other",
    );
    // Keep warm catalogs (especially PasarGuard) — only drop in-flight errors.
    setCatalogs((prev) => {
      const next: Record<number, PanelCatalog> = {};
      for (const [key, cat] of Object.entries(prev)) {
        if (!cat || cat.loading) continue;
        if (cat.groups.length || cat.inbounds.length || cat.protocols.length) {
          next[Number(key)] = cat;
          attemptedRef.current.add(Number(key));
        }
      }
      return next;
    });
    loadingRef.current = new Set();
    const nextPicks: PanelPick[] = [];
    const seeded = new Set<number>();
    for (const gp of group.panels || []) {
      const panel = panelMap[gp.panel_id];
      const type = panel?.type || (gp.panel_type as PanelType | undefined);
      nextPicks.push(configToPick(gp.panel_id, gp.config || {}, type));
      // Prevent catalog load from reseeding & wiping saved coeffs / selections
      seeded.add(gp.panel_id);
    }
    seededRef.current = seeded;
    setPicks(nextPicks);
    setCoeffDrafts({});
    setOpen(true);
  }

  // Deep-link from config lookup: /groups?group=ID
  useEffect(() => {
    const raw = searchParams.get("group");
    if (!raw || !groups.length || !panels.length) return;
    if (deepLinkDone.current === raw) return;
    const id = Number(raw);
    if (!Number.isFinite(id)) return;
    const g = groups.find((x) => x.id === id);
    if (!g) return;
    deepLinkDone.current = raw;
    setActiveTab(g.category_id == null ? null : g.category_id);
    setHighlightId(g.id);
    openEdit(g);
    setSearchParams({}, { replace: true });
    window.setTimeout(() => {
      document
        .getElementById(`group-row-${g.id}`)
        ?.scrollIntoView({ behavior: "smooth", block: "center" });
    }, 80);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [groups, panels, searchParams, setSearchParams]);

  useEffect(() => {
    if (highlightId == null) return;
    const t = window.setTimeout(() => setHighlightId(null), 3500);
    return () => window.clearTimeout(t);
  }, [highlightId]);

  function selectionSummary(panel: Panel, pick: PanelPick, cat?: PanelCatalog) {
    if ((!cat || cat.loading) && panel.type === "pasarguard" && pick.group_ids.length) {
      return `${pick.group_ids.length} گروه (در حال تازه‌سازی…)`;
    }
    if (!cat || cat.loading) return "در حال دریافت…";
    if (cat.error) return "خطا در دریافت";
    if (panel.type === "sanaei") return `${pick.inbound_ids.length} از ${cat.inbounds.length} اینباند`;
    if (panel.type === "pasarguard") return `${pick.group_ids.length} از ${cat.groups.length} گروه`;
    if (panel.type === "marzban") {
      return `${pick.protocols.length} از ${cat.protocols.length} پروتکل`;
    }
    if (panel.type === "rebecca" || panel.type === "guard") {
      return pick.protocols.length
        ? `${pick.protocols.length} از ${cat.protocols.length} سرویس`
        : `خودکار · ${cat.protocols.length} سرویس`;
    }
    if (panel.type === "astra") {
      return "اوتباندهای نود آسترا (همهٔ سالم‌ها)";
    }
    return "";
  }

  const activeCat = activeTab != null ? categories.find((c) => c.id === activeTab) : null;

  return (
    <div className="admin-page">
      <h1 className="page-title">دسته‌بندی‌ها</h1>
      <p className="page-sub">
        گروه‌ها را در دسته‌ها (مثل مستقیم، تانل، گیمینگ) مرتب کنید. گروه جدید پیش‌فرض در «همه گروه‌ها»
        می‌آید مگر روی تب دسته دیگری باشید. مصرف Astra = جمع (مصرف خام × ضریب هر گروه).
      </p>

      {msg && (
        <p
          className={
            /ناموفق|خطا|الزامی|وارد کنید/.test(msg)
              ? "admin-toast err"
              : /موفق|به‌روز|ذخیره|حذف شد|دسته|ساخته|اضافه|عوض/.test(msg)
                ? "admin-toast ok"
                : "admin-toast err"
          }
        >
          {msg}
        </p>
      )}

      {panelFilter != null && (
        <div className="panels-reorder-banner panel-groups-filter">
          <Layers size={17} aria-hidden="true" />
          <span>
            گروه‌های متصل به <b dir="auto">{filteredPanelName}</b>
          </span>
          <button type="button" className="btn ghost sm" onClick={clearPanelFilter}>
            <X size={14} /> حذف فیلتر پنل
          </button>
        </div>
      )}

      <div className="toolbar">
        <div className="admin-search">
          <Search size={16} strokeWidth={2} />
          <input
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="جستجوی گروه (نام، تگ، پنل، دسته…)"
            aria-label="جستجوی گروه"
            dir="auto"
          />
          {!!search.trim() && (
            <button
              type="button"
              className="admin-search-clear"
              onClick={() => setSearch("")}
              aria-label="پاک کردن جستجو"
            >
              <X size={14} />
            </button>
          )}
        </div>
        <span className="muted">
          {panelFilter != null
            ? groupsFailed
              ? "دریافت گروه‌ها ناموفق بود"
              : !groupsReady
                ? "در حال دریافت گروه‌ها…"
                : searchQ
                  ? `${toFaDigits(visibleGroups.length)} از ${toFaDigits(panelGroups.length)} گروه`
                  : `${toFaDigits(panelGroups.length)} گروه`
            : searchQ
            ? `${toFaDigits(visibleGroups.length)} از ${toFaDigits(groups.length)} گروه`
            : (
              <>
                {toFaDigits(visibleGroups.length)} گروه
                {activeCat ? ` در «${activeCat.name}»` : " بدون دسته"}
                <span className="groups-total-hint"> · کل {toFaDigits(groups.length)}</span>
              </>
            )}
        </span>
        {panelFilter != null ? null : reorderMode ? (
          <>
            <button
              type="button"
              className="btn ghost"
              disabled={reorderMut.isPending}
              onClick={cancelReorder}
            >
              انصراف
            </button>
            <button
              type="button"
              className="btn toolbar-primary"
              disabled={reorderMut.isPending || reorderIds.length < 2}
              onClick={() => reorderMut.mutate(reorderIds)}
            >
              <ListOrdered size={16} />
              {reorderMut.isPending ? "در حال ذخیره…" : "ذخیره ترتیب"}
            </button>
          </>
        ) : (
          <>
            <button
              type="button"
              className="btn"
              disabled={visibleGroups.length < 2 || !!searchQ}
              title={
                searchQ
                  ? "برای مرتب‌سازی، جستجو را پاک کنید"
                  : visibleGroups.length < 2
                    ? "حداقل دو گروه در این تب لازم است"
                    : "جابه‌جایی گروه‌های این تب با درگ"
              }
              onClick={beginReorder}
            >
              <ListOrdered size={16} />
              ترتیب گروه‌ها
            </button>
            <button className="btn toolbar-primary" onClick={openCreate}>
              <Plus size={16} />
              گروه جدید
            </button>
          </>
        )}
      </div>

      {panelFilter == null && reorderMode ? (
        <div className="panels-reorder-banner" role="status">
          <GripVertical size={16} />
          <span>
            ترتیب «{activeCat?.name || "همه گروه‌ها"}» — ردیف را بکشید و رها کنید، بعد ذخیره کنید
          </span>
        </div>
      ) : null}

      {panelFilter == null && <div className="groups-cat-bar" role="tablist" aria-label="دسته‌بندی گروه‌ها">
        <button
          type="button"
          role="tab"
          aria-selected={activeTab == null}
          className={`groups-cat-tab${activeTab == null ? " active" : ""}`}
          onClick={() => setActiveTab(null)}
        >
          همه گروه‌ها
          <span className="groups-cat-count">{toFaDigits(uncategorizedCount)} گروه</span>
        </button>
        {categories.map((c) => (
          <button
            key={c.id}
            type="button"
            role="tab"
            aria-selected={activeTab === c.id}
            className={`groups-cat-tab${activeTab === c.id ? " active" : ""}`}
            onClick={() => setActiveTab(c.id)}
            onDoubleClick={() => {
              setCatName(c.name);
              setCatModal({ edit: c });
            }}
            title="دبل‌کلیک برای ویرایش نام"
          >
            {c.name}
            <span className="groups-cat-count" title="تعداد گروه‌ها">{toFaDigits(c.groups_count)} گروه</span>
            <UserCountBadge count={userCounts.data?.categories[c.id]} failed={userCounts.isError}
              scope="category" />
          </button>
        ))}
        <button
          type="button"
          className="groups-cat-add"
          onClick={() => {
            setCatName("");
            setCatModal("create");
          }}
          title="دسته جدید"
        >
          <FolderPlus size={16} />
          <span>دسته جدید</span>
        </button>
        {activeCat && (
          <button
            type="button"
            className="groups-cat-manage"
            onClick={() => {
              setCatName(activeCat.name);
              setCatModal({ edit: activeCat });
            }}
          >
            <Pencil size={14} />
            ویرایش دسته
          </button>
        )}
        {activeCat && (
          <button
            type="button"
            className="groups-cat-manage"
            title="افزودن گروه‌های جدید دسته به ساب کاربران متصل به این دسته"
            disabled={resyncCat.isPending}
            onClick={() => resyncCat.mutate(activeCat.id)}
          >
            <RefreshCw size={14} className={resyncCat.isPending ? "configs-spin" : undefined} />
            {resyncCat.isPending ? "همگام‌سازی…" : "همگام‌سازی ساب کاربران"}
          </button>
        )}
      </div>}

      {panelFilter != null && groupsFailed ? (
        <div className="admin-empty">
          <p>دریافت فهرست گروه‌های پنل ناموفق بود</p>
          <button type="button" className="btn ghost" onClick={() => void refetchGroups()}>
            تلاش دوباره
          </button>
        </div>
      ) : isLoading ? (
        <div className="admin-skel">
          <div className="admin-skel-card" />
          <div className="admin-skel-card" />
        </div>
      ) : panelFilter != null && visibleGroups.length === 0 ? (
        <div className="admin-empty groups-empty-tab">
          <Layers size={32} strokeWidth={1.4} />
          <p>{searchQ && panelGroups.length > 0 ? "گروهی با این جستجو پیدا نشد" : "این پنل به هیچ گروهی متصل نیست"}</p>
          {searchQ && panelGroups.length > 0 && (
            <button type="button" className="btn ghost" onClick={() => setSearch("")}>
              پاک کردن جستجو
            </button>
          )}
        </div>
      ) : groups.length === 0 ? (
        <div className="admin-empty">
          <Layers size={36} strokeWidth={1.4} />
          <p>گروهی تعریف نشده</p>
          <button className="btn" onClick={openCreate}>
            ساخت اولین گروه
          </button>
        </div>
      ) : visibleGroups.length === 0 ? (
        <div className="admin-empty groups-empty-tab">
          <Layers size={32} strokeWidth={1.4} />
          <p>
            {searchQ
              ? `نتیجه‌ای برای «${search.trim()}» پیدا نشد`
              : activeTab == null
                ? "گروه بدون دسته‌ای نیست — از دکمه جابه‌جایی گروه را به اینجا برگردانید"
                : `در «${activeCat?.name || "این دسته"}» گروهی نیست`}
          </p>
          {searchQ ? (
            <button className="btn ghost" type="button" onClick={() => setSearch("")}>
              پاک کردن جستجو
            </button>
          ) : (
            <button className="btn" onClick={openCreate}>
              ساخت گروه در این تب
            </button>
          )}
        </div>
      ) : panelFilter == null && reorderMode ? (
        <div className="panels-reorder-list" role="list" aria-label="مرتب‌سازی گروه‌ها">
          {reorderGroups.map((g, index) => {
            const panelN = (g.panels || []).length;
            const kind = String(g.order_kind || "other").toLowerCase();
            const kindLabel =
              kind === "direct"
                ? "مستقیم"
                : kind === "tunnel"
                  ? "تانل"
                  : kind === "gaming"
                    ? "گیمینگ"
                    : "سایر";
            return (
              <div
                key={g.id}
                role="listitem"
                className={`panels-reorder-row${dragOverId === g.id ? " is-over" : ""}${
                  draggingId === g.id ? " is-dragging" : ""
                }`}
                draggable={!reorderMut.isPending}
                onDragStart={(e) => {
                  dragGroupId.current = g.id;
                  setDraggingId(g.id);
                  try {
                    e.dataTransfer.setData("text/plain", String(g.id));
                    e.dataTransfer.effectAllowed = "move";
                  } catch {
                    /* ignore */
                  }
                }}
                onDragOver={(e) => {
                  e.preventDefault();
                  try {
                    e.dataTransfer.dropEffect = "move";
                  } catch {
                    /* ignore */
                  }
                  setDragOverId(g.id);
                }}
                onDragLeave={() => {
                  setDragOverId((cur) => (cur === g.id ? null : cur));
                }}
                onDrop={(e) => {
                  e.preventDefault();
                  let from = dragGroupId.current;
                  if (from == null) {
                    try {
                      const raw = e.dataTransfer.getData("text/plain");
                      const n = Number(raw);
                      if (Number.isFinite(n)) from = n;
                    } catch {
                      /* ignore */
                    }
                  }
                  dragGroupId.current = null;
                  setDraggingId(null);
                  setDragOverId(null);
                  if (from != null) moveReorderId(from, g.id);
                }}
                onDragEnd={() => {
                  dragGroupId.current = null;
                  setDraggingId(null);
                  setDragOverId(null);
                }}
              >
                <span className="panels-reorder-handle" aria-hidden>
                  <GripVertical size={18} />
                </span>
                <span className="panels-reorder-index">{toFaDigits(index + 1)}</span>
                <div className="panels-reorder-main">
                  <b>{g.name}</b>
                  <small>
                    {g.description?.trim() ||
                      `${toFaDigits(panelN)} پنل · ${kindLabel}`}
                  </small>
                </div>
                <div className="panels-reorder-actions">
                  <button
                    type="button"
                    className="btn ghost icon"
                    title="بالا"
                    disabled={reorderMut.isPending || index === 0}
                    onClick={(e) => {
                      e.stopPropagation();
                      shiftReorderId(g.id, -1);
                    }}
                  >
                    <ChevronUp size={16} />
                  </button>
                  <button
                    type="button"
                    className="btn ghost icon"
                    title="پایین"
                    disabled={
                      reorderMut.isPending || index >= reorderGroups.length - 1
                    }
                    onClick={(e) => {
                      e.stopPropagation();
                      shiftReorderId(g.id, 1);
                    }}
                  >
                    <ChevronDown size={16} />
                  </button>
                </div>
                <UserCountBadge count={userCounts.data?.groups[g.id]} failed={userCounts.isError}
                  scope="group" />
                <span className="badge muted">{toFaDigits(panelN)} پنل</span>
                <span className={`badge ${g.is_disabled ? "err" : "ok"}`}>
                  {g.is_disabled ? "غیرفعال" : "فعال"}
                </span>
              </div>
            );
          })}
        </div>
      ) : (
        <div className="groups-list">
          {visibleGroups.map((g) => (
            <article
              key={g.id}
              id={`group-row-${g.id}`}
              className={`groups-row${g.is_disabled ? " is-off" : ""}${
                highlightId === g.id ? " is-highlight" : ""
              }`}
            >
              <div className="groups-row-main">
                <div className="groups-row-title">
                  <b>{g.name}</b>
                  {g.description ? <span className="groups-row-desc">{g.description}</span> : null}
                </div>
                <div className="groups-row-meta">
                  <span className={`badge ${g.is_disabled ? "err" : "ok"}`}>
                    {g.is_disabled ? "غیرفعال" : "فعال"}
                  </span>
                  {searchQ || panelFilter != null ? (
                    <span className="badge muted">
                      {g.category_id == null
                        ? "بدون دسته"
                        : catNameById.get(g.category_id) || `دسته #${g.category_id}`}
                    </span>
                  ) : null}
                  <UserCountBadge count={userCounts.data?.groups[g.id]} failed={userCounts.isError}
                    scope="group" />
                  <span className="badge muted">{toFaDigits((g.panels || []).length)} پنل</span>
                  {cuts.failed ? <span className="badge err">وضعیت حذف نامشخص</span> :
                    cuts.groups.has(g.id) && <span className="badge muted">
                      {cuts.groups.get(g.id)?.toLocaleString("fa-IR")} حذف در انتظار تأیید پنل
                    </span>}
                  <GroupCoverage group={g} applied={appliedAt[g.id]} counts={userCounts.isError ? undefined : userCounts.data} />
                  {(g.config_tag || "").trim() ? (
                    <span className="badge muted" dir="ltr">
                      {(g.config_tag || "").trim()}
                    </span>
                  ) : null}
                  {(() => {
                    const k = String(g.order_kind || "other").toLowerCase();
                    const label =
                      k === "direct"
                        ? "مستقیم"
                        : k === "tunnel"
                          ? "تانل"
                          : k === "gaming"
                            ? "گیمینگ"
                            : "سایر";
                    return (
                      <span className="badge muted" title="نوع ترتیب ساب">
                        {label}
                      </span>
                    );
                  })()}
                  {g.usage_cost != null ? (
                    <span
                      className="badge muted"
                      title="هزینه مصرف این گروه"
                    >
                      هزینه {toFaDigits(formatUsageCostInput(g.usage_cost))}
                    </span>
                  ) : null}
                </div>
                <div className="groups-row-chips">
                  {(g.panels || []).map((p) => {
                    const coeff = parseCoeff(
                      (p.config as { coefficient?: number } | undefined)?.coefficient,
                      1
                    );
                    return (
                      <span key={p.panel_id} className="badge muted">
                        {p.panel_name || panelMap[p.panel_id]?.name || `#${p.panel_id}`}
                        {coeff !== 1 ? ` · ×${formatCoeffInput(coeff)}` : ""}
                      </span>
                    );
                  })}
                  {(g.panels || []).length === 0 && (
                    <span className="muted" style={{ fontSize: "0.82rem" }}>
                      بدون پنل
                    </span>
                  )}
                </div>
              </div>
              <div className="groups-row-actions">
                <button
                  type="button"
                  className="btn ghost sm"
                  disabled={resyncGroup.isPending && resyncingGroupId === g.id}
                  title="پنل اضافه‌شده ساخته می‌شود؛ پنل حذف‌شده از ساب و پنل اصلی پاک می‌شود. حتی اگر طول بکشد در پس‌زمینه تمام می‌شود."
                  onClick={() => {
                    const n = (g.panels || []).length;
                    const inCat = g.category_id != null;
                    const ok = window.confirm(
                      `اعمال تغییرات پنل‌های گروه «${g.name}» روی ساب؟\n` +
                        `• پنل جدید / ناقص (${toFaDigits(n)} پنل گروه): برای اعضایی که حجم و اعتبار زمانی دارند ساخته و به ساب اضافه می‌شود\n` +
                        `• پنل‌های سالم قبلی دست نمی‌خورند\n` +
                        `• پنل حذف‌شده: کانفیگ مربوط به همین گروه حذف می‌شود و مصرف ثبت‌شده در حساب می‌ماند\n` +
                        (inCat
                          ? `• این گروه در دسته است — اول عضویت کاربران دسته، بعد حذف/اضافه پنل\n`
                          : "") +
                        `اگر حجم کاربر تمام باشد، بقیه کانفیگ‌ها مثل قبل خاموش می‌مانند.`
                    );
                    if (ok) resyncGroup.mutate(g.id);
                  }}
                >
                  <RefreshCw
                    size={14}
                    className={
                      resyncGroup.isPending && resyncingGroupId === g.id
                        ? "configs-spin"
                        : undefined
                    }
                  />
                  {resyncGroup.isPending && resyncingGroupId === g.id
                    ? "در حال اعمال…"
                    : "اعمال پنل‌ها روی ساب"}
                </button>
                <button
                  type="button"
                  className="btn ghost sm"
                  onClick={() => setMoveGroup(g)}
                  title="جابه‌جایی به دسته دیگر"
                >
                  <ArrowRightLeft size={14} />
                  جابه‌جایی
                </button>
                <button type="button" className="btn ghost sm" onClick={() => openEdit(g)}>
                  <Pencil size={14} />
                  ویرایش
                </button>
                <button
                  type="button"
                  className="btn danger sm"
                  onClick={() => setConfirmGroup(g)}
                >
                  <Trash2 size={14} />
                  حذف
                </button>
              </div>
            </article>
          ))}
        </div>
      )}

      {open && (
        <div
          className="modal-backdrop"
          onClick={() => !save.isPending && resetModal()}
        >
          <div className="modal modal-lg" onClick={(e) => e.stopPropagation()}>
            <header className="modal-head">
              <div>
                <h3>{isEdit ? "ویرایش گروه" : "ساخت گروه"}</h3>
                <p className="modal-sub">
                  {isEdit
                    ? "نام، پنل‌ها، ضریب ساب و تنظیمات هر پنل را تغییر دهید"
                    : "پنل را انتخاب کنید؛ لیست اینباند/گروه/پروتکل از پنل گرفته می‌شود و به‌صورت پیش‌فرض همه انتخاب‌اند"}
                </p>
              </div>
              <button
                type="button"
                className="modal-close"
                onClick={() => !save.isPending && resetModal()}
                aria-label="بستن"
              >
                ×
              </button>
            </header>
            <form onSubmit={onSubmit}>
              <div className="field">
                <label>نام گروه</label>
                <input required minLength={3} value={name} onChange={(e) => setName(e.target.value)} />
              </div>
              <div className="field">
                <label>توضیح</label>
                <input value={description} onChange={(e) => setDescription(e.target.value)} />
              </div>

              <div className="field">
                <label>متن روی کانفیگ‌های این گروه در ساب (اختیاری)</label>
                <input
                  value={configTag}
                  maxLength={200}
                  onChange={(e) => setConfigTag(e.target.value)}
                  placeholder="مثلاً گیگی باضریبx1.2 — خالی = بدون متن اضافه"
                />
                <p className="field-hint" dir="ltr">
                  {configTag.trim()
                    ? `#1. ${configTag.trim()} 2.5G | user`
                    : "#1. 2.5G | user"}
                </p>
                <p className="field-hint">
                  ضریب اعشاری (x1.2 / ۱.۵) کامل می‌ماند — حداکثر ۲۰۰ کاراکتر
                  {configTag.trim() ? ` (${configTag.trim().length}/200)` : ""}.
                  فقط روی کانفیگ‌های همین گروه است؛ بعد از ذخیره، ساب را یک‌بار
                  Force Update کنید (کلاینت ممکن است تا یک ساعت کش کند).
                </p>
              </div>

              <div className="field">
                <label>نوع ترتیب ساب</label>
                <select
                  value={orderKind}
                  onChange={(e) =>
                    setOrderKind(
                      e.target.value as "direct" | "tunnel" | "gaming" | "other",
                    )
                  }
                  aria-label="نوع ترتیب ساب"
                >
                  <option value="direct">مستقیم</option>
                  <option value="tunnel">تانل</option>
                  <option value="gaming">گیمینگ</option>
                  <option value="other">سایر / بعد از سهمیه‌ها</option>
                </select>
                <p className="field-hint">
                  ترتیب ساب فقط از این گزینه است (با یا بدون تست اپ). اسم کانفیگ
                  تاثیری ندارد. چیدمان ثابت: اول ۶۰ مستقیم، سپس ۱۸ تانل، سپس ۲
                  گیمینگ (با حداقل ۲ کانفیگ از هر پنل داخل این ۸۰ تا)، سپس ۲۰
                  باقی‌مانده چرخشی. اگر نوعی کم باشد، همان سهم خالی می‌ماند.
                </p>
              </div>

              <div className="field">
                <label>هزینه مصرف (اختیاری)</label>
                <input
                  type="text"
                  inputMode="decimal"
                  dir="ltr"
                  value={usageCost}
                  onChange={(e) => {
                    // Allow digits + one decimal separator (٫ / , / .)
                    let v = e.target.value
                      .replace(/[۰-۹]/g, (d) => "۰۱۲۳۴۵۶۷۸۹".indexOf(d).toString())
                      .replace(/[٠-٩]/g, (d) => "٠١٢٣٤٥٦٧٨٩".indexOf(d).toString())
                      .replace(/[^\d.,٫]/g, "");
                    v = v.replace(/٫/g, ".").replace(/,/g, ".");
                    const firstDot = v.indexOf(".");
                    if (firstDot >= 0) {
                      v =
                        v.slice(0, firstDot + 1) +
                        v.slice(firstDot + 1).replace(/\./g, "");
                    }
                    setUsageCost(v);
                  }}
                  placeholder="مثلاً ۵٫۵ یا ۷"
                  aria-label="هزینه مصرف گروه"
                />
                <p className="field-hint">
                  برای گروه‌های تانل: هزینه کمتر زودتر می‌آید (مثلاً ۵٫۵ بعد ۷، هر کدام تا
                  ۳۵ کانفیگ). اعشار مجاز است. روی سرعت ساب اثر ندارد.
                </p>
              </div>

              <label className="muted" style={{ fontSize: "0.86rem", display: "block", marginBottom: 8 }}>
                انتخاب پنل‌ها و مسیرها
              </label>
              <div className="check-list">
                {panels.map((p) => {
                  const on = selectedIds.has(p.id);
                  const pick = picks.find((x) => x.panel_id === p.id);
                  const cat = catalogs[p.id];
                  const panelOff = !p.is_active;
                  return (
                    <div
                      key={p.id}
                      className={`group-panel-block${on ? " on" : ""}${
                        panelOff ? " is-off" : ""
                      }`}
                    >
                      <label className="check-item">
                        <input
                          type="checkbox"
                          checked={on}
                          disabled={panelOff && !on}
                          onChange={() => togglePanel(p)}
                          title={
                            panelOff && !on
                              ? "این پنل خاموش است — اول از صفحه پنل‌ها روشن کنید"
                              : undefined
                          }
                        />
                        <span>
                          {p.name}{" "}
                          <span className="badge muted">{p.type}</span>
                          {panelOff ? (
                            <span className="badge err">خاموش</span>
                          ) : null}
                        </span>
                        {on && pick && (
                          <span className="group-pick-count">
                            {selectionSummary(p, pick, cat)}
                          </span>
                        )}
                      </label>

                      {on && pick && p.type === "astra" && (
                        <div className="group-panel-routes">
                          <p className="field-hint">
                            اوتباندها از صفحهٔ «اوتباندها»ی همین پنل مدیریت می‌شوند. با ساخت یوزر، همهٔ
                            اوتباندهای سالم در ساب می‌آیند و مصرف روی نود آسترا قطع می‌شود.
                          </p>
                          <div className="user-create-grid" style={{ marginTop: 12 }}>
                            <div className="field" style={{ marginBottom: 0 }}>
                              <label>ضریب ساب Astra</label>
                              <input
                                type="text"
                                inputMode="decimal"
                                dir="ltr"
                                placeholder="1"
                                autoComplete="off"
                                value={
                                  coeffDrafts[p.id] !== undefined
                                    ? coeffDrafts[p.id]
                                    : formatCoeffInput(pick.coefficient)
                                }
                                onChange={(e) => {
                                  const v = e.target.value;
                                  setCoeffDrafts((prev) => ({ ...prev, [p.id]: v }));
                                  const n = parseCoeff(v, NaN);
                                  if (!Number.isNaN(n)) {
                                    updatePick(p.id, { coefficient: n });
                                  }
                                }}
                                onBlur={() => {
                                  const draft = coeffDrafts[p.id];
                                  const n = parseCoeff(
                                    draft !== undefined ? draft : pick.coefficient,
                                    1
                                  );
                                  updatePick(p.id, { coefficient: n });
                                  setCoeffDrafts((prev) => {
                                    const next = { ...prev };
                                    delete next[p.id];
                                    return next;
                                  });
                                }}
                              />
                            </div>
                            <div className="field" style={{ marginBottom: 0 }}>
                              <label>محدودیت IP (اختیاری)</label>
                              <input
                                type="number"
                                min={0}
                                dir="ltr"
                                placeholder="0 = بدون محدودیت"
                                value={pick.limit_ip || ""}
                                onChange={(e) =>
                                  updatePick(p.id, {
                                    limit_ip: Math.max(0, Number(e.target.value) || 0),
                                  })
                                }
                              />
                            </div>
                          </div>
                        </div>
                      )}

                      {on && pick && p.type !== "astra" && (
                        <div className="group-panel-routes">
                          <div className="inbound-head">
                            <div>
                              <h4>
                                {p.type === "sanaei"
                                  ? "اینباندها"
                                  : p.type === "pasarguard"
                                    ? "گروه‌های ریموت"
                                    : p.type === "rebecca" || p.type === "guard"
                                      ? "سرویس‌ها"
                                      : "پروتکل‌ها"}
                              </h4>
                              <p className="field-hint">
                                {p.type === "rebecca"
                                  ? "یک سرویس انتخاب کنید؛ خالی = اولین سرویس پنل. کانفیگ‌ها از همان سرویس می‌آیند."
                                  : p.type === "guard"
                                    ? "یک یا چند سرویس گارد را انتخاب کنید؛ خالی = اولین سرویس."
                                    : "پیش‌فرض همه انتخاب‌اند — هر کدام را که نمی‌خواهید خاموش کنید"}
                              </p>
                            </div>
                            <div className="group-route-actions">
                              <button
                                type="button"
                                className="btn ghost sm"
                                onClick={() => selectAll(p)}
                                disabled={!cat || (!(cat.groups.length || cat.inbounds.length || cat.protocols.length) && !!cat.loading)}
                              >
                                همه
                              </button>
                              <button
                                type="button"
                                className="btn ghost sm"
                                onClick={() => clearAll(p)}
                                disabled={!cat}
                              >
                                هیچ‌کدام
                              </button>
                              <button
                                type="button"
                                className="btn ghost sm"
                                onClick={() => void loadCatalog(p, true)}
                                disabled={!!cat?.loading}
                              >
                                {cat?.loading ? "…" : "تازه‌سازی"}
                              </button>
                            </div>
                          </div>

                          {cat?.error && (
                            <p className="error">
                              {cat.error}{" "}
                              <button
                                type="button"
                                className="btn ghost sm"
                                onClick={() => void loadCatalog(p, true)}
                              >
                                تلاش دوباره
                              </button>
                            </p>
                          )}
                          {(!cat || cat.loading) &&
                            !(p.type === "pasarguard" && (pick.group_ids.length || (cat?.groups.length ?? 0))) && (
                            <p className="muted">در حال دریافت از پنل…</p>
                          )}
                          {p.type === "pasarguard" &&
                            (!cat || cat.loading) &&
                            pick.group_ids.length > 0 &&
                            !(cat?.groups.length) && (
                            <div className="inbound-list">
                              <p className="muted" style={{ marginBottom: 8 }}>
                                در حال تازه‌سازی لیست… ({toFaDigits(pick.group_ids.length)} گروه انتخاب‌شده — ذخیره مجاز است)
                              </p>
                              {pick.group_ids.map((gid) => (
                                <button
                                  key={gid}
                                  type="button"
                                  className="inbound-item selected"
                                  onClick={() => toggleGroupId(p.id, gid)}
                                >
                                  <span className="inbound-check" aria-hidden>✓</span>
                                  <span className="inbound-body">
                                    <strong>Group #{gid}</strong>
                                    <small>ID {gid} · از ذخیره قبلی</small>
                                  </span>
                                </button>
                              ))}
                            </div>
                          )}

                          {p.type === "sanaei" && cat && !cat.loading && cat.inbounds.length > 0 && (
                            <div className="inbound-list">
                              {cat.inbounds.map((ib) => {
                                const selected = pick.inbound_ids.includes(ib.id);
                                return (
                                  <button
                                    key={ib.id}
                                    type="button"
                                    className={`inbound-item${selected ? " selected" : ""}${!ib.enable ? " off" : ""}`}
                                    onClick={() => toggleInbound(p.id, ib.id)}
                                  >
                                    <span className="inbound-check" aria-hidden>
                                      {selected ? "✓" : ""}
                                    </span>
                                    <span className="inbound-body">
                                      <strong>{ib.remark?.trim() || `Inbound #${ib.id}`}</strong>
                                      <small>
                                        ID {ib.id}
                                        {ib.protocol ? ` · ${ib.protocol}` : ""}
                                        {ib.port != null ? ` · پورت ${ib.port}` : ""}
                                        {!ib.enable ? " · غیرفعال" : ""}
                                      </small>
                                    </span>
                                  </button>
                                );
                              })}
                            </div>
                          )}

                          {p.type === "pasarguard" && cat && cat.groups.length > 0 && (
                            <div className="inbound-list">
                              {cat.loading && (
                                <p className="muted" style={{ marginBottom: 8 }}>
                                  در حال تازه‌سازی لیست گروه‌ها…
                                </p>
                              )}
                              {cat.groups.map((g) => {
                                const selected = pick.group_ids.includes(g.id);
                                return (
                                  <button
                                    key={g.id}
                                    type="button"
                                    className={`inbound-item${selected ? " selected" : ""}${g.is_disabled ? " off" : ""}`}
                                    onClick={() => toggleGroupId(p.id, g.id)}
                                  >
                                    <span className="inbound-check" aria-hidden>
                                      {selected ? "✓" : ""}
                                    </span>
                                    <span className="inbound-body">
                                      <strong>{g.name}</strong>
                                      <small>
                                        ID {g.id}
                                        {g.is_disabled ? " · غیرفعال" : ""}
                                      </small>
                                    </span>
                                  </button>
                                );
                              })}
                            </div>
                          )}

                          {(p.type === "rebecca" || p.type === "guard") &&
                            cat &&
                            !cat.loading &&
                            cat.protocols.length > 0 && (
                              <div className="inbound-list">
                                {cat.protocols.map((proto) => {
                                  const selected = pick.protocols.includes(proto.protocol);
                                  const label =
                                    proto.service_name ||
                                    proto.protocol.replace(/^service-/i, "Service ");
                                  const multi = p.type === "guard";
                                  return (
                                    <button
                                      key={proto.protocol}
                                      type="button"
                                      className={`inbound-item${selected ? " selected" : ""}${proto.is_disabled ? " off" : ""}`}
                                      onClick={() => {
                                        if (multi) {
                                          const next = selected
                                            ? pick.protocols.filter((x) => x !== proto.protocol)
                                            : [...pick.protocols, proto.protocol];
                                          const marz_inbounds: Record<string, string[]> = {};
                                          for (const name of next) {
                                            const row = cat.protocols.find((x) => x.protocol === name);
                                            marz_inbounds[name] = [...(row?.tags || [])];
                                          }
                                          updatePick(p.id, { protocols: next, marz_inbounds });
                                        } else {
                                          updatePick(p.id, {
                                            protocols: selected ? [] : [proto.protocol],
                                            marz_inbounds: selected
                                              ? {}
                                              : { [proto.protocol]: [...(proto.tags || [])] },
                                          });
                                        }
                                      }}
                                    >
                                      <span className="inbound-check" aria-hidden>
                                        {selected ? "✓" : ""}
                                      </span>
                                      <span className="inbound-body">
                                        <strong>{label}</strong>
                                        <small dir="ltr">
                                          ID {proto.service_id ?? proto.protocol}
                                          {proto.inbound_count
                                            ? ` · ${proto.inbound_count} host`
                                            : ""}
                                          {proto.is_disabled ? " · مشکل‌دار" : ""}
                                        </small>
                                      </span>
                                    </button>
                                  );
                                })}
                              </div>
                            )}

                          {p.type === "marzban" &&
                            cat &&
                            !cat.loading &&
                            cat.protocols.length > 0 && (
                              <div className="marz-proto-list">
                                {cat.protocols.map((proto) => {
                                  const selected = pick.protocols.includes(proto.protocol);
                                  const selectedTags = pick.marz_inbounds[proto.protocol] || [];
                                  const tags = proto.tags || [];
                                  return (
                                    <div
                                      key={proto.protocol}
                                      className={`marz-proto-block${selected ? " on" : ""}`}
                                    >
                                      <button
                                        type="button"
                                        className={`inbound-item${selected ? " selected" : ""}`}
                                        onClick={() =>
                                          toggleProtocol(p.id, proto.protocol, tags)
                                        }
                                      >
                                        <span className="inbound-check" aria-hidden>
                                          {selected ? "✓" : ""}
                                        </span>
                                        <span className="inbound-body">
                                          <strong dir="ltr">{proto.protocol}</strong>
                                          <small>
                                            {selected
                                              ? `${selectedTags.length} از ${tags.length} اینباند`
                                              : tags.length
                                                ? `${tags.length} inbound`
                                                : "بدون inbound"}
                                          </small>
                                        </span>
                                      </button>
                                      {selected && tags.length > 0 && (
                                        <div className="marz-tag-list">
                                          {tags.map((tag) => {
                                            const tagOn = selectedTags.includes(tag);
                                            return (
                                              <button
                                                key={tag}
                                                type="button"
                                                className={`marz-tag${tagOn ? " on" : ""}`}
                                                dir="ltr"
                                                onClick={() =>
                                                  toggleMarzTag(p.id, proto.protocol, tag)
                                                }
                                              >
                                                <span className="inbound-check" aria-hidden>
                                                  {tagOn ? "✓" : ""}
                                                </span>
                                                {tag}
                                              </button>
                                            );
                                          })}
                                        </div>
                                      )}
                                    </div>
                                  );
                                })}
                              </div>
                            )}

                          {cat &&
                            !cat.loading &&
                            !cat.error &&
                            ((p.type === "sanaei" && !cat.inbounds.length) ||
                              (p.type === "pasarguard" && !cat.groups.length) ||
                              ((p.type === "marzban" ||
                                p.type === "rebecca" ||
                                p.type === "guard") &&
                                !cat.protocols.length)) && (
                              <p className="muted inbound-empty">
                                {p.type === "rebecca"
                                  ? "سرویسی در پنل ربکا پیدا نشد — اول در داشبورد ربکا Service بسازید"
                                  : p.type === "guard"
                                    ? "سرویسی در پنل گارد پیدا نشد — اول در داشبورد گارد Service بسازید"
                                    : "موردی در این پنل پیدا نشد"}
                              </p>
                            )}

                          {p.type === "sanaei" &&
                            pick.inbound_ids.length > 0 &&
                            cat?.inbounds.length ? (
                            <div className="inbound-picked">
                              <span className="inbound-picked-label">انتخاب‌شده:</span>
                              <div className="inbound-chips">
                                {cat.inbounds
                                  .filter((ib) => pick.inbound_ids.includes(ib.id))
                                  .map((ib) => (
                                    <button
                                      key={ib.id}
                                      type="button"
                                      className="inbound-chip on"
                                      onClick={() => toggleInbound(p.id, ib.id)}
                                    >
                                      <span>{inboundLabel(ib)}</span>
                                      <i aria-hidden>×</i>
                                    </button>
                                  ))}
                              </div>
                            </div>
                          ) : null}

                          <div className="user-create-grid" style={{ marginTop: 12 }}>
                            <div className="field" style={{ marginBottom: 0 }}>
                              <label>ضریب ساب Astra</label>
                              <input
                                type="text"
                                inputMode="decimal"
                                dir="ltr"
                                placeholder="1"
                                autoComplete="off"
                                value={
                                  coeffDrafts[p.id] !== undefined
                                    ? coeffDrafts[p.id]
                                    : formatCoeffInput(pick.coefficient)
                                }
                                onChange={(e) => {
                                  const v = e.target.value;
                                  setCoeffDrafts((prev) => ({ ...prev, [p.id]: v }));
                                  const n = parseCoeff(v, NaN);
                                  if (!Number.isNaN(n)) {
                                    updatePick(p.id, { coefficient: n });
                                  }
                                }}
                                onBlur={() => {
                                  const draft = coeffDrafts[p.id];
                                  const n = parseCoeff(
                                    draft !== undefined ? draft : pick.coefficient,
                                    1
                                  );
                                  updatePick(p.id, { coefficient: n });
                                  setCoeffDrafts((prev) => {
                                    const next = { ...prev };
                                    delete next[p.id];
                                    return next;
                                  });
                                }}
                              />
                              <p className="field-hint" style={{ marginBottom: 0 }}>
                                ۱ = همان حجم دانلود · ۱.۳۳ = مصرف Astra برابر خام × ۱.۳۳. هر عدد مثبت پذیرفته می‌شود.
                              </p>
                            </div>
                            <div className="field" style={{ marginBottom: 0 }}>
                              <label>محدودیت IP (اختیاری)</label>
                              <input
                                type="number"
                                min={0}
                                dir="ltr"
                                placeholder="0 = بدون محدودیت"
                                value={pick.limit_ip || ""}
                                onChange={(e) =>
                                  updatePick(p.id, {
                                    limit_ip: Math.max(0, Number(e.target.value) || 0),
                                  })
                                }
                              />
                              <p className="field-hint" style={{ marginBottom: 0 }}>
                                روی پنل ریموت هنگام ساخت کاربر
                              </p>
                            </div>
                          </div>
                        </div>
                      )}
                    </div>
                  );
                })}
                {panels.length === 0 && <p className="muted">اول یک پنل اضافه کنید</p>}
              </div>

              {save.isError && <p className="error">{(save.error as Error).message}</p>}
              {isEdit ? (
                <p className="muted" style={{ margin: "8px 0 0", fontSize: "0.85rem" }}>
                  با ذخیره، پنل جدید برای همه کاربران این گروه روی پنل اصلی ساخته می‌شود.
                  پنل برداشته‌شده از ساب‌های قدیم و جدید و از خود پنل اصلی (همه انواع پنل)
                  حذف می‌شود.
                </p>
              ) : null}

              <footer className="modal-foot">
                <button
                  type="button"
                  className="btn ghost"
                  disabled={save.isPending}
                  onClick={resetModal}
                >
                  انصراف
                </button>
                <button className="btn" disabled={save.isPending || !picks.length}>
                  {save.isPending ? "در حال ذخیره…" : isEdit ? "ذخیره تغییرات" : "ذخیره گروه"}
                </button>
              </footer>
            </form>
          </div>
        </div>
      )}

      {confirmGroup && (
        <div
          className="modal-backdrop"
          onClick={() => !remove.isPending && setConfirmGroup(null)}
        >
          <div className="modal" onClick={(e) => e.stopPropagation()}>
            <header className="modal-head">
              <div>
                <h3>تأیید حذف گروه</h3>
                <p className="modal-sub">
                  کانفیگ این گروه از ساب کاربران و از همه پنل‌های ریموت حذف می‌شود
                </p>
              </div>
              <button
                type="button"
                className="modal-close"
                onClick={() => setConfirmGroup(null)}
                aria-label="بستن"
              >
                ×
              </button>
            </header>
            <p style={{ margin: "0 0 16px", lineHeight: 1.7 }}>
              مطمئنید می‌خواهید گروه <strong>{confirmGroup.name}</strong> را حذف کنید؟
              <br />
              <span className="muted" style={{ fontSize: "0.9rem" }}>
                {(confirmGroup.panels || []).length} پنل — کانفیگ‌های همین گروه از پنل‌ها و
                ساب پاک می‌شود. خود کاربر در Astra می‌ماند.
              </span>
            </p>
            {remove.isError && (
              <p className="error" style={{ whiteSpace: "pre-wrap", lineHeight: 1.6 }}>
                {(remove.error as Error).message}
                <br />
                <span className="muted" style={{ fontSize: "0.85rem" }}>
                  اگر قطع ساب انجام شده، یک‌بار دیگر بزنید تا ردیف گروه هم پاک شود.
                  حذف/خاموش از پنل اصلی بعد از قطع ساب در پس‌زمینه انجام می‌شود.
                </span>
              </p>
            )}
            <footer className="modal-foot">
              <button
                type="button"
                className="btn ghost"
                disabled={remove.isPending}
                onClick={() => setConfirmGroup(null)}
              >
                انصراف
              </button>
              <button
                type="button"
                className="btn danger"
                disabled={remove.isPending}
                onClick={() => remove.mutate(confirmGroup.id)}
              >
                {remove.isPending ? "در حال حذف…" : "بله، حذف از سایت"}
              </button>
            </footer>
          </div>
        </div>
      )}

      {moveGroup && (
        <div
          className="modal-backdrop"
          onClick={() => !moveMut.isPending && setMoveGroup(null)}
        >
          <div className="modal" onClick={(e) => e.stopPropagation()}>
            <header className="modal-head">
              <div>
                <h3>جابه‌جایی گروه</h3>
                <p className="modal-sub">
                  «{moveGroup.name}» را به کدام دسته ببرید؟
                </p>
              </div>
              <button
                type="button"
                className="modal-close"
                onClick={() => setMoveGroup(null)}
                aria-label="بستن"
              >
                ×
              </button>
            </header>
            <div className="groups-move-list">
              <button
                type="button"
                className={`groups-move-opt${moveGroup.category_id == null ? " current" : ""}`}
                disabled={moveMut.isPending || moveGroup.category_id == null}
                onClick={() => moveMut.mutate({ id: moveGroup.id, category_id: null })}
              >
                <span>همه گروه‌ها</span>
                <span className="muted">بدون دسته</span>
              </button>
              {categories.map((c) => (
                <button
                  key={c.id}
                  type="button"
                  className={`groups-move-opt${moveGroup.category_id === c.id ? " current" : ""}`}
                  disabled={moveMut.isPending || moveGroup.category_id === c.id}
                  onClick={() => moveMut.mutate({ id: moveGroup.id, category_id: c.id })}
                >
                  <span>{c.name}</span>
                  <span className="muted">{toFaDigits(c.groups_count)} گروه</span>
                </button>
              ))}
              {categories.length === 0 && (
                <p className="muted" style={{ margin: "8px 0 0", fontSize: "0.86rem" }}>
                  هنوز دسته‌ای نساخته‌اید — اول «دسته جدید» را بزنید.
                </p>
              )}
            </div>
            {moveMut.isError && (
              <p className="error">{(moveMut.error as Error).message}</p>
            )}
            <footer className="modal-foot">
              <button
                type="button"
                className="btn ghost"
                disabled={moveMut.isPending}
                onClick={() => setMoveGroup(null)}
              >
                بستن
              </button>
            </footer>
          </div>
        </div>
      )}

      {catModal && (
        <div
          className="modal-backdrop"
          onClick={() => !saveCategory.isPending && !deleteCategory.isPending && setCatModal(null)}
        >
          <div className="modal" onClick={(e) => e.stopPropagation()}>
            <header className="modal-head">
              <div>
                <h3>{catModal === "create" ? "دسته جدید" : "ویرایش دسته"}</h3>
                <p className="modal-sub">
                  {catModal === "create"
                    ? "مثلاً مستقیم، تانل، گیمینگ"
                    : "تغییر نام یا حذف دسته — گروه‌هایش به «همه گروه‌ها» برمی‌گردند"}
                </p>
              </div>
              <button
                type="button"
                className="modal-close"
                onClick={() => setCatModal(null)}
                aria-label="بستن"
              >
                ×
              </button>
            </header>
            <form
              onSubmit={(e) => {
                e.preventDefault();
                saveCategory.mutate();
              }}
            >
              <div className="field">
                <label>نام دسته</label>
                <input
                  required
                  maxLength={48}
                  value={catName}
                  onChange={(e) => setCatName(e.target.value)}
                  placeholder="مثلاً گیمینگ"
                  autoFocus
                />
              </div>
              {saveCategory.isError && (
                <p className="error">{(saveCategory.error as Error).message}</p>
              )}
              {deleteCategory.isError && (
                <p className="error">{(deleteCategory.error as Error).message}</p>
              )}
              <footer className="modal-foot">
                {catModal !== "create" && typeof catModal === "object" && (
                  <button
                    type="button"
                    className="btn danger"
                    disabled={saveCategory.isPending || deleteCategory.isPending}
                    onClick={() => {
                      if (
                        window.confirm(
                          `فقط دسته «${catModal.edit.name}» حذف شود؟\nگروه‌های داخلش پاک نمی‌شوند و همه به تب «همه گروه‌ها» منتقل می‌شوند.`,
                        )
                      ) {
                        deleteCategory.mutate(catModal.edit.id);
                      }
                    }}
                  >
                    {deleteCategory.isPending ? "…" : "حذف دسته"}
                  </button>
                )}
                <button
                  type="button"
                  className="btn ghost"
                  disabled={saveCategory.isPending || deleteCategory.isPending}
                  onClick={() => setCatModal(null)}
                >
                  انصراف
                </button>
                <button
                  type="submit"
                  className="btn"
                  disabled={saveCategory.isPending || !catName.trim()}
                >
                  {saveCategory.isPending
                    ? "…"
                    : catModal === "create"
                      ? "ساخت"
                      : "ذخیره"}
                </button>
              </footer>
            </form>
          </div>
        </div>
      )}

    </div>
  );
}
