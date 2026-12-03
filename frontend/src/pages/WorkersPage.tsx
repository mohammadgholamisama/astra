import { FormEvent, useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Cable,
  Check,
  Pencil,
  Plus,
  Radio,
  Search,
  Server,
  Sparkles,
  Trash2,
  Unplug,
} from "lucide-react";
import { ApiError, api } from "../lib/api";
import { toFaDigits } from "../lib/format";

type WorkerPanelBrief = {
  id: number;
  name: string;
  type: string;
  is_active: boolean;
};

type WorkerNode = {
  id: number;
  name: string;
  base_url: string;
  is_active: boolean;
  status: string;
  last_seen_at: string | null;
  last_error: string | null;
  ssh_host: string | null;
  ssh_user: string | null;
  listen_port: number;
  panels: WorkerPanelBrief[];
  panel_ids: number[];
  token?: string | null;
  install_command?: string | null;
  install_ok?: boolean | null;
  install_log?: string | null;
  message?: string | null;
};

type WorkerProbeResult = {
  ok: boolean;
  worker_id: number;
  name: string;
  status: string;
  agent_ok: boolean;
  agent_error?: string | null;
  agent_latency_ms?: number | null;
  ssh_tcp_ok?: boolean | null;
  last_error?: string | null;
  message: string;
  worker?: WorkerNode | null;
};

type PanelBrief = { id: number; name: string; type: string; is_active: boolean };

type PanelOwner = { id: number; name: string };

function WorkerPanelPicker({
  panels,
  selected,
  onChange,
  disabled,
  currentWorkerId,
  ownership,
}: {
  panels: PanelBrief[];
  selected: number[];
  onChange: (ids: number[]) => void;
  disabled?: boolean;
  /** When set, panels owned by other workers are locked (grey, not addable). */
  currentWorkerId?: number | null;
  ownership?: Record<number, PanelOwner>;
}) {
  const [q, setQ] = useState("");
  const selectedSet = useMemo(() => new Set(selected), [selected]);
  const activePanels = useMemo(
    () => panels.filter((p) => p.is_active !== false),
    [panels]
  );
  function isLockedToOther(panelId: number): PanelOwner | null {
    if (!ownership) return null;
    const owner = ownership[panelId];
    if (!owner) return null;
    // Create-worker modal: any owned panel is locked.
    if (currentWorkerId == null) return owner;
    if (owner.id !== currentWorkerId) return owner;
    return null;
  }
  const filtered = useMemo(() => {
    const needle = q.trim().toLowerCase();
    const list = [...activePanels].sort((a, b) => {
      const aOn = selectedSet.has(a.id) ? 0 : 1;
      const bOn = selectedSet.has(b.id) ? 0 : 1;
      if (aOn !== bOn) return aOn - bOn;
      // Locked (on another worker) go last.
      const aLock = isLockedToOther(a.id) ? 1 : 0;
      const bLock = isLockedToOther(b.id) ? 1 : 0;
      if (aLock !== bLock) return aLock - bLock;
      return a.name.localeCompare(b.name, "fa");
    });
    if (!needle) return list;
    return list.filter(
      (p) =>
        p.name.toLowerCase().includes(needle) ||
        p.type.toLowerCase().includes(needle) ||
        String(p.id).includes(needle) ||
        (ownership?.[p.id]?.name || "").toLowerCase().includes(needle)
    );
  }, [activePanels, q, selectedSet, ownership, currentWorkerId]);
  // Select-all only toggles panels this worker can own (not locked elsewhere).
  const selectableIds = filtered
    .filter((p) => !isLockedToOther(p.id))
    .map((p) => p.id);
  const allOn =
    selectableIds.length > 0 &&
    selectableIds.every((id) => selectedSet.has(id));
  const selectedPanels = activePanels.filter((p) => selectedSet.has(p.id));
  const takenElsewhere = useMemo(() => {
    return activePanels.filter((p) => isLockedToOther(p.id)).length;
  }, [activePanels, ownership, currentWorkerId]);

  function toggle(id: number) {
    if (isLockedToOther(id)) return;
    if (selectedSet.has(id)) onChange(selected.filter((x) => x !== id));
    else onChange([...selected, id]);
  }

  return (
    <div className="worker-panel-picker">
      <div className="worker-panel-picker-head">
        <div className="worker-panel-search">
          <Search size={15} aria-hidden />
          <input
            type="search"
            value={q}
            onChange={(e) => setQ(e.target.value)}
            placeholder="جستجوی نام، نوع یا ورکر…"
            disabled={disabled}
            autoComplete="off"
          />
        </div>
        <div className="worker-panel-picker-actions">
          <button
            type="button"
            className="worker-panel-link-btn"
            disabled={disabled || selectableIds.length === 0}
            onClick={() => {
              if (allOn) {
                onChange(
                  selected.filter((id) => !selectableIds.includes(id))
                );
              } else {
                onChange(
                  Array.from(new Set([...selected, ...selectableIds]))
                );
              }
            }}
          >
            {allOn ? "لغو همهٔ فیلتر" : "انتخاب همهٔ فیلتر"}
          </button>
          {selected.length > 0 && (
            <button
              type="button"
              className="worker-panel-link-btn danger"
              disabled={disabled}
              onClick={() => onChange([])}
            >
              پاک‌کردن انتخاب
            </button>
          )}
          <span className="worker-panel-count">
            {toFaDigits(selected.length)} از{" "}
            {toFaDigits(activePanels.length - takenElsewhere)} آزاد
            {takenElsewhere > 0
              ? ` · ${toFaDigits(takenElsewhere)} قفل روی ورکر دیگر`
              : ""}
          </span>
        </div>
      </div>

      {(currentWorkerId != null || takenElsewhere > 0) && (
        <p className="worker-panel-hint muted">
          هر پنل فقط روی یک ورکر است. پنل‌های تخصیص‌شده به ورکر دیگر خاکستری و
          قفل‌اند — برای جابه‌جایی اول از ورکر قبلی بردارید.
        </p>
      )}

      {selectedPanels.length > 0 && (
        <div className="worker-panel-selected" aria-label="پنل‌های انتخاب‌شده">
          {selectedPanels.map((p) => (
            <button
              key={p.id}
              type="button"
              className="worker-panel-tag"
              disabled={disabled}
              onClick={() => toggle(p.id)}
              title="حذف از انتخاب"
            >
              <span>{p.name}</span>
              <span aria-hidden>×</span>
            </button>
          ))}
        </div>
      )}

      <div className="worker-panel-list" role="list">
        {filtered.length === 0 ? (
          <p className="muted worker-panel-empty">پنلی پیدا نشد</p>
        ) : (
          filtered.map((p) => {
            const on = selectedSet.has(p.id);
            const lockedOwner = isLockedToOther(p.id);
            const locked = Boolean(lockedOwner);
            const rowDisabled = Boolean(disabled || locked);
            return (
              <label
                key={p.id}
                role="listitem"
                className={`worker-panel-row${on ? " on" : ""}${
                  locked ? " taken is-disabled" : ""
                }${disabled && !locked ? " is-disabled" : ""}`}
                title={
                  lockedOwner
                    ? `روی «${lockedOwner.name}» است — اینجا قابل افزودن نیست`
                    : undefined
                }
                onClick={(e) => {
                  if (locked) {
                    e.preventDefault();
                    e.stopPropagation();
                  }
                }}
              >
                <input
                  type="checkbox"
                  checked={on && !locked}
                  disabled={rowDisabled}
                  onChange={() => toggle(p.id)}
                />
                <span className="worker-panel-check" aria-hidden>
                  {on && !locked ? (
                    <Check size={13} strokeWidth={2.5} />
                  ) : null}
                </span>
                <span className="worker-panel-row-body">
                  <b>{p.name}</b>
                  <span className="worker-panel-type" dir="ltr">
                    {p.type}
                  </span>
                </span>
                {lockedOwner ? (
                  <span className="worker-panel-owner">
                    روی {lockedOwner.name}
                  </span>
                ) : null}
              </label>
            );
          })
        )}
      </div>
    </div>
  );
}

export default function WorkersPage() {
  const qc = useQueryClient();
  const [workerOpen, setWorkerOpen] = useState(false);
  const [workerName, setWorkerName] = useState("");
  const [workerHost, setWorkerHost] = useState("");
  const [workerSshUser, setWorkerSshUser] = useState("root");
  const [workerSshPass, setWorkerSshPass] = useState("");
  const [workerSshPort, setWorkerSshPort] = useState("22");
  const [workerPort, setWorkerPort] = useState("2090");
  const [workerPanelIds, setWorkerPanelIds] = useState<number[]>([]);
  const [createdWorker, setCreatedWorker] = useState<WorkerNode | null>(null);
  const [confirmWorker, setConfirmWorker] = useState<WorkerNode | null>(null);
  const [assignWorker, setAssignWorker] = useState<WorkerNode | null>(null);
  const [reinstallWorker, setReinstallWorker] = useState<WorkerNode | null>(null);
  const [reinstallPass, setReinstallPass] = useState("");
  const [editWorker, setEditWorker] = useState<WorkerNode | null>(null);
  const [editWorkerName, setEditWorkerName] = useState("");
  const [bulkWorkerOpen, setBulkWorkerOpen] = useState(false);
  const [bulkWorkerText, setBulkWorkerText] = useState("");
  const [workerActionMsg, setWorkerActionMsg] = useState<{
    type: "ok" | "err";
    text: string;
  } | null>(null);

  const [bulkProbeRunning, setBulkProbeRunning] = useState(false);
  const [bulkProbeMsg, setBulkProbeMsg] = useState<{
    type: "ok" | "err";
    text: string;
  } | null>(null);
  const [probeResults, setProbeResults] = useState<
    Record<number, WorkerProbeResult>
  >({});

  const { data: workers = [], isLoading: workersLoading } = useQuery({
    queryKey: ["workers"],
    queryFn: () => api<WorkerNode[]>("/api/admin/workers"),
    refetchInterval: 20000,
  });

  const { data: allPanels = [] } = useQuery({
    queryKey: ["panels-brief"],
    queryFn: () => api<PanelBrief[]>("/api/admin/panels"),
  });

  const panelOwnership = useMemo(() => {
    const map: Record<number, PanelOwner> = {};
    for (const w of workers) {
      for (const pid of w.panel_ids || []) {
        map[pid] = { id: w.id, name: w.name };
      }
    }
    return map;
  }, [workers]);

  const createWorker = useMutation({
    mutationFn: () =>
      api<WorkerNode>("/api/admin/workers", {
        method: "POST",
        timeoutMs: 480_000,
        body: JSON.stringify({
          name: workerName.trim(),
          ssh_host: workerHost.trim(),
          ssh_user: workerSshUser.trim() || "root",
          ssh_password: workerSshPass,
          ssh_port: Number(workerSshPort) || 22,
          listen_port: Number(workerPort) || 2090,
          panel_ids: workerPanelIds,
          auto_install: true,
        }),
      }),
    onSuccess: (res) => {
      qc.invalidateQueries({ queryKey: ["workers"] });
      setCreatedWorker(res);
      setWorkerOpen(false);
      setWorkerName("");
      setWorkerHost("");
      setWorkerSshUser("root");
      setWorkerSshPass("");
      setWorkerSshPort("22");
      setWorkerPort("2090");
      setWorkerPanelIds([]);
    },
  });

  const reinstallMut = useMutation({
    mutationFn: () =>
      api<WorkerNode>(`/api/admin/workers/${reinstallWorker!.id}/reinstall`, {
        method: "POST",
        timeoutMs: 480_000,
        body: JSON.stringify({ ssh_password: reinstallPass }),
      }),
    onSuccess: (res) => {
      qc.invalidateQueries({ queryKey: ["workers"] });
      setCreatedWorker(res);
      setReinstallWorker(null);
      setReinstallPass("");
    },
  });

  const removeWorker = useMutation({
    mutationFn: (id: number) =>
      api(`/api/admin/workers/${id}`, { method: "DELETE" }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["workers"] });
      setConfirmWorker(null);
    },
  });

  const rotateWorker = useMutation({
    mutationFn: (id: number) =>
      api<WorkerNode>(`/api/admin/workers/${id}/rotate-token`, {
        method: "POST",
      }),
    onSuccess: (res) => {
      qc.invalidateQueries({ queryKey: ["workers"] });
      setCreatedWorker(res);
    },
  });

  const [probingWorkerId, setProbingWorkerId] = useState<number | null>(null);

  const probeWorker = useMutation({
    mutationFn: async (id: number) => {
      setProbingWorkerId(id);
      try {
        return await api<WorkerProbeResult>(`/api/admin/workers/${id}/probe`, {
          method: "POST",
          timeoutMs: 12_000,
        });
      } finally {
        setProbingWorkerId(null);
      }
    },
    onSuccess: (res) => {
      setProbeResults((prev) => ({ ...prev, [res.worker_id]: res }));
      // Patch row immediately — don't wait for refetch (was looking like «هیچی»).
      if (res.worker) {
        qc.setQueryData<WorkerNode[] | undefined>(["workers"], (prev) => {
          if (!prev) return prev;
          return prev.map((w) =>
            w.id === res.worker_id ? { ...w, ...res.worker } : w
          );
        });
      } else {
        qc.setQueryData<WorkerNode[] | undefined>(["workers"], (prev) => {
          if (!prev) return prev;
          return prev.map((w) =>
            w.id === res.worker_id
              ? {
                  ...w,
                  status: res.status || w.status,
                  last_error: res.last_error ?? null,
                  last_seen_at: res.ok
                    ? new Date().toISOString()
                    : w.last_seen_at,
                }
              : w
          );
        });
      }
      void qc.invalidateQueries({ queryKey: ["workers"] });
      const ms =
        typeof res.agent_latency_ms === "number" && res.agent_latency_ms >= 0
          ? ` · ${toFaDigits(res.agent_latency_ms)}ms`
          : "";
      setBulkProbeMsg(null);
      setWorkerActionMsg({
        type: res.ok ? "ok" : "err",
        text:
          (res.message || (res.ok ? "آنلاین" : "قطع")) +
          (res.ok ? ms : ""),
      });
    },
    onError: (e) => {
      setBulkProbeMsg(null);
      setWorkerActionMsg({
        type: "err",
        text: e instanceof Error ? e.message : "تست ناموفق",
      });
    },
  });

  const renameWorker = useMutation({
    mutationFn: ({ id, name }: { id: number; name: string }) =>
      api<WorkerNode>(`/api/admin/workers/${id}`, {
        method: "PUT",
        body: JSON.stringify({ name }),
      }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["workers"] });
      setEditWorker(null);
      setEditWorkerName("");
      setWorkerActionMsg({ type: "ok", text: "نام ورکر ذخیره شد" });
    },
    onError: (e) => {
      setWorkerActionMsg({
        type: "err",
        text: e instanceof Error ? e.message : "تغییر نام ناموفق",
      });
    },
  });

  const bulkCreateWorkers = useMutation({
    mutationFn: (workers: {
      name: string;
      ssh_host: string;
      ssh_user: string;
      ssh_password: string;
      ssh_port?: number;
      listen_port?: number;
    }[]) =>
      api<{
        created: WorkerNode[];
        failed: { name: string; ssh_host: string; message: string }[];
        message: string;
      }>("/api/admin/workers/bulk", {
        method: "POST",
        timeoutMs: 120_000,
        body: JSON.stringify({
          workers,
          auto_install: true,
          balance_panels: true,
        }),
      }),
    onSuccess: (res) => {
      qc.invalidateQueries({ queryKey: ["workers"] });
      setBulkWorkerOpen(false);
      setBulkWorkerText("");
      const failN = res.failed?.length || 0;
      setWorkerActionMsg({
        type: failN ? "err" : "ok",
        text:
          res.message ||
          `${toFaDigits(res.created?.length || 0)} ورکر · ${toFaDigits(failN)} خطا`,
      });
      if (res.created?.[0]) setCreatedWorker(res.created[0]);
    },
    onError: (e) => {
      setWorkerActionMsg({
        type: "err",
        text: e instanceof Error ? e.message : "ساخت گروهی ناموفق",
      });
    },
  });

  const balanceWorkers = useMutation({
    mutationFn: () =>
      api<{ ok: boolean; balanced: Record<string, number[]> }>(
        "/api/admin/workers/balance-panels",
        { method: "POST", timeoutMs: 60_000 }
      ),
    onSuccess: (res) => {
      qc.invalidateQueries({ queryKey: ["workers"] });
      const n = Object.values(res.balanced || {}).reduce(
        (a, ids) => a + (ids?.length || 0),
        0
      );
      setWorkerActionMsg({
        type: "ok",
        text: `پنل‌ها تقسیم شد — ${toFaDigits(n)} پنل روی ${toFaDigits(
          Object.keys(res.balanced || {}).length
        )} ورکر`,
      });
    },
    onError: (e) => {
      setWorkerActionMsg({
        type: "err",
        text: e instanceof Error ? e.message : "تقسیم پنل ناموفق",
      });
    },
  });

  const saveAssign = useMutation({
    mutationFn: ({ id, panel_ids }: { id: number; panel_ids: number[] }) =>
      api<WorkerNode>(`/api/admin/workers/${id}/panels`, {
        method: "PUT",
        body: JSON.stringify({ panel_ids }),
      }),
    onSuccess: (res) => {
      const assigned = new Set(res.panel_ids || []);
      qc.setQueryData<WorkerNode[] | undefined>(["workers"], (prev) => {
        if (!prev) return prev;
        return prev.map((w) => {
          if (w.id === res.id) return { ...w, ...res };
          // Exclusive assign — strip panels that moved onto this worker.
          const panels = (w.panels || []).filter((p) => !assigned.has(p.id));
          const panel_ids = (w.panel_ids || []).filter((id) => !assigned.has(id));
          return { ...w, panels, panel_ids };
        });
      });
      void qc.invalidateQueries({ queryKey: ["workers"] });
      setAssignWorker(null);
      setWorkerPanelIds([]);
      setWorkerActionMsg({
        type: "ok",
        text: `تخصیص ذخیره شد — ${toFaDigits(res.panel_ids?.length || 0)} پنل`,
      });
    },
    onError: (e) => {
      setWorkerActionMsg({
        type: "err",
        text: e instanceof Error ? e.message : "ذخیره تخصیص ناموفق",
      });
    },
  });

  function parseBulkWorkerLines(raw: string) {
    const out: {
      name: string;
      ssh_host: string;
      ssh_user: string;
      ssh_password: string;
    }[] = [];
    for (const line of raw.split(/\r?\n/)) {
      const t = line.trim();
      if (!t || t.startsWith("#")) continue;
      const parts = t.split(/[|\t,]+/).map((x) => x.trim()).filter(Boolean);
      // name|ip|user|pass  OR  name|ip|pass  OR  ip|pass
      if (parts.length >= 4) {
        out.push({
          name: parts[0],
          ssh_host: parts[1],
          ssh_user: parts[2] || "root",
          ssh_password: parts[3],
        });
      } else if (parts.length === 3) {
        out.push({
          name: parts[0],
          ssh_host: parts[1],
          ssh_user: "root",
          ssh_password: parts[2],
        });
      } else if (parts.length === 2) {
        out.push({
          name: `Worker-${parts[0]}`,
          ssh_host: parts[0],
          ssh_user: "root",
          ssh_password: parts[1],
        });
      }
    }
    return out;
  }

  const activePanels = useMemo(
    () => allPanels.filter((p) => p.is_active !== false),
    [allPanels]
  );
  const unassignedPanels = useMemo(
    () => activePanels.filter((p) => !panelOwnership[p.id]),
    [activePanels, panelOwnership]
  );
  const onlineN = workers.filter((w) => w.status === "online").length;
  const offlineN = workers.filter((w) => w.status === "offline").length;

  async function probeAllWorkers() {
    if (!workers.length || bulkProbeRunning) return;
    setBulkProbeRunning(true);
    setBulkProbeMsg(null);
    const next: Record<number, WorkerProbeResult> = {};
    let okN = 0;
    let failN = 0;
    // Parallel probes (cap 4) — sequential was very slow for many workers.
    const queue = [...workers];
    async function runOne(w: (typeof workers)[number]) {
      try {
        const res = await api<WorkerProbeResult>(
          `/api/admin/workers/${w.id}/probe`,
          { method: "POST", timeoutMs: 12_000 }
        );
        next[w.id] = res;
        if (res.ok && res.agent_ok) okN += 1;
        else failN += 1;
        if (res.worker) {
          qc.setQueryData<WorkerNode[] | undefined>(["workers"], (prev) => {
            if (!prev) return prev;
            return prev.map((row) =>
              row.id === res.worker_id ? { ...row, ...res.worker } : row
            );
          });
        } else {
          qc.setQueryData<WorkerNode[] | undefined>(["workers"], (prev) => {
            if (!prev) return prev;
            return prev.map((row) =>
              row.id === res.worker_id
                ? {
                    ...row,
                    status: res.status || row.status,
                    last_error: res.last_error ?? row.last_error,
                  }
                : row
            );
          });
        }
      } catch (e) {
        failN += 1;
        const message =
          e instanceof ApiError
            ? e.message
            : e instanceof Error
              ? e.message
              : "خطای تست";
        next[w.id] = {
          ok: false,
          worker_id: w.id,
          name: w.name,
          status: "offline",
          agent_ok: false,
          agent_error: message,
          message,
        };
      }
    }
    const concurrency = Math.min(4, queue.length);
    const runners: Promise<void>[] = [];
    for (let i = 0; i < concurrency; i += 1) {
      runners.push(
        (async () => {
          while (queue.length) {
            const w = queue.shift();
            if (!w) break;
            setProbingWorkerId(w.id);
            await runOne(w);
          }
        })()
      );
    }
    await Promise.all(runners);
    setProbingWorkerId(null);
    setProbeResults((prev) => ({ ...prev, ...next }));
    void qc.invalidateQueries({ queryKey: ["workers"] });
    setBulkProbeMsg({
      type: failN === 0 ? "ok" : "err",
      text:
        failN === 0
          ? `همهٔ ${toFaDigits(okN)} ورکر آنلاین و وصل‌اند`
          : `${toFaDigits(okN)} وصل · ${toFaDigits(failN)} قطع/خطا از ${toFaDigits(
              workers.length
            )} ورکر`,
    });
    setBulkProbeRunning(false);
  }

  return (
    <div className="admin-page workers-page">
      <header className="workers-hero">
        <div className="workers-hero-copy">
          <p className="workers-kicker">اتصال و توزیع بار</p>
          <h1 className="page-title">ورکرها</h1>
          <p className="page-sub">
            سرورهای Worker برای ساخت و مصرف پنل‌ها — ببین کدام ورکر آنلاین است، کدام
            پنل هنوز وصل نشده، و با یک تست کلی وضعیت همه را چک کن.
          </p>
        </div>
        <div className="workers-hero-actions">
          <button
            type="button"
            className="btn ghost"
            disabled={balanceWorkers.isPending || workers.length < 2}
            onClick={() => balanceWorkers.mutate()}
            title="تقسیم یکنواخت پنل‌ها بین ورکرها"
          >
            {balanceWorkers.isPending ? "…" : "تقسیم پنل‌ها"}
          </button>
          <button
            type="button"
            className="btn ghost"
            onClick={() => setBulkWorkerOpen(true)}
          >
            چندتایی
          </button>
          <button
            type="button"
            className="btn"
            disabled={bulkProbeRunning || workers.length === 0}
            onClick={() => void probeAllWorkers()}
          >
            <Radio size={16} />
            {bulkProbeRunning ? "در حال تست همه…" : "تست کلی ورکرها"}
          </button>
          <button
            type="button"
            className="btn toolbar-primary"
            onClick={() => setWorkerOpen(true)}
          >
            <Plus size={16} />
            افزودن سرور
          </button>
        </div>
      </header>

      <section className="workers-stats" aria-label="خلاصه وضعیت">
        <div className="workers-stat">
          <Server size={18} />
          <div>
            <span>ورکرها</span>
            <strong>{toFaDigits(workers.length)}</strong>
          </div>
        </div>
        <div className="workers-stat ok">
          <Cable size={18} />
          <div>
            <span>آنلاین</span>
            <strong>{toFaDigits(onlineN)}</strong>
          </div>
        </div>
        <div className="workers-stat err">
          <Unplug size={18} />
          <div>
            <span>قطع</span>
            <strong>{toFaDigits(offlineN)}</strong>
          </div>
        </div>
        <div className="workers-stat warn">
          <Unplug size={18} />
          <div>
            <span>پنل بدون ورکر</span>
            <strong>{toFaDigits(unassignedPanels.length)}</strong>
          </div>
        </div>
      </section>

      {(bulkProbeMsg || workerActionMsg) && (
        <p
          className={
            (bulkProbeMsg || workerActionMsg)!.type === "ok" ? "ok" : "error"
          }
          style={{ margin: 0 }}
        >
          {(bulkProbeMsg || workerActionMsg)!.text}
        </p>
      )}

      {createdWorker && (
        <div
          className={`admin-toast ${createdWorker.install_ok === false ? "err" : "ok"} admin-key-reveal`}
        >
          <div>
            <strong>
              {createdWorker.message ||
                (createdWorker.install_ok
                  ? "Worker نصب و آماده است"
                  : "وضعیت Worker")}
            </strong>
            <p className="muted" style={{ marginTop: 6 }} dir="ltr">
              {createdWorker.base_url} · {createdWorker.status}
            </p>
            {createdWorker.install_log ? (
              <code
                dir="ltr"
                className="admin-key-value"
                style={{
                  whiteSpace: "pre-wrap",
                  maxHeight: 160,
                  overflow: "auto",
                  display: "block",
                  marginTop: 8,
                  fontSize: 11,
                }}
              >
                {createdWorker.install_log.slice(-2500)}
              </code>
            ) : null}
          </div>
          <button
            type="button"
            className="btn ghost sm"
            onClick={() => setCreatedWorker(null)}
          >
            بستن
          </button>
        </div>
      )}

      <section className="workers-panel workers-unassigned" aria-label="پنل‌های بدون ورکر">
        <header className="workers-panel-head">
          <div>
            <h2>پنل‌های وصل‌نشده به ورکر</h2>
            <p>
              این پنل‌های فعال هنوز روی هیچ Workerی نیستند و از مسیر اصلی پنل کار
              می‌کنند.
            </p>
          </div>
          <span className="badge muted">
            {toFaDigits(unassignedPanels.length)} پنل
          </span>
        </header>
        {unassignedPanels.length === 0 ? (
          <p className="muted" style={{ margin: 0 }}>
            همهٔ پنل‌های فعال به ورکر وصل‌اند.
          </p>
        ) : (
          <ul className="workers-unassigned-list">
            {unassignedPanels.map((p) => (
              <li key={p.id}>
                <b>{p.name}</b>
                <span className="workers-unassigned-type" dir="ltr">
                  {p.type}
                </span>
              </li>
            ))}
          </ul>
        )}
      </section>

      <section className="workers-panel" aria-label="لیست ورکرها">
        <header className="workers-panel-head">
          <div>
            <h2>سرورهای Worker</h2>
            <p>
              IP و یوزر/رمز SSH بده؛ نصب خودکار می‌شود — ساخت و مصرف پنل‌ها روی
              Worker، با failover به همین سرور
            </p>
          </div>
        </header>

        {workersLoading ? (
          <p className="muted">در حال بارگذاری…</p>
        ) : workers.length === 0 ? (
          <p className="muted" style={{ margin: 0 }}>
            هنوز Workerای اضافه نشده — یک VPS جدا بسازید تا ساخت و مصرف سنگین از
            پنل اصلی جدا شود
          </p>
        ) : (
          <div className="groups-list">
            {workers.map((w) => {
              const probe = probeResults[w.id];
              return (
                <article key={w.id} className="groups-row">
                  <div className="groups-row-main">
                    <div className="groups-row-title">
                      <b>{w.name}</b>
                      <span className="groups-row-desc" dir="ltr">
                        {w.base_url}
                        {w.ssh_host
                          ? ` · ssh ${w.ssh_user || "root"}@${w.ssh_host}`
                          : ""}
                      </span>
                    </div>
                    <div className="groups-row-meta">
                      <span
                        className={`badge ${
                          w.status === "online"
                            ? "ok"
                            : w.status === "offline"
                              ? "err"
                              : "muted"
                        }`}
                      >
                        {w.status === "online"
                          ? "آنلاین"
                          : w.status === "offline"
                            ? "قطع"
                            : "نامشخص"}
                      </span>
                      <span className="badge muted">
                        {toFaDigits(w.panel_ids?.length || 0)} پنل
                      </span>
                      {!w.is_active ? (
                        <span className="badge err">غیرفعال</span>
                      ) : null}
                      {probe ? (
                        <span
                          className={`badge ${probe.ok && probe.agent_ok ? "ok" : "err"}`}
                          title={probe.message}
                        >
                          {probe.ok && probe.agent_ok
                            ? probe.agent_latency_ms != null
                              ? `تست ${toFaDigits(String(probe.agent_latency_ms))}ms`
                              : "تست OK"
                            : "تست ناموفق"}
                        </span>
                      ) : null}
                    </div>
                    {w.last_error ? (
                      <p
                        className="muted"
                        style={{ margin: "6px 0 0", fontSize: 12, lineHeight: 1.45 }}
                        dir="auto"
                        title={w.last_error}
                      >
                        {w.last_error}
                      </p>
                    ) : null}
                    {w.panels?.length ? (
                      <p className="workers-row-panels muted">
                        {w.panels.map((p) => p.name).join(" · ")}
                      </p>
                    ) : null}
                  </div>
                  <div className="groups-row-actions">
                    <button
                      type="button"
                      className="btn ghost sm"
                      disabled={
                        (probeWorker.isPending && probingWorkerId === w.id) ||
                        bulkProbeRunning
                      }
                      onClick={() => probeWorker.mutate(w.id)}
                      title="تست دقیق agent و پورت SSH"
                    >
                      {probeWorker.isPending && probingWorkerId === w.id
                        ? "…"
                        : "تست"}
                    </button>
                    <button
                      type="button"
                      className="btn ghost sm"
                      onClick={() => {
                        setEditWorker(w);
                        setEditWorkerName(w.name);
                      }}
                      title="ویرایش نام"
                    >
                      <Pencil size={14} />
                    </button>
                    <button
                      type="button"
                      className="btn ghost sm"
                      onClick={() => {
                        setAssignWorker(w);
                        setWorkerPanelIds(w.panel_ids || []);
                      }}
                    >
                      پنل‌ها
                    </button>
                    <button
                      type="button"
                      className="btn ghost sm"
                      onClick={() => {
                        setReinstallWorker(w);
                        setReinstallPass("");
                      }}
                    >
                      نصب مجدد
                    </button>
                    <button
                      type="button"
                      className="btn ghost sm"
                      onClick={() => rotateWorker.mutate(w.id)}
                    >
                      توکن جدید
                    </button>
                    <button
                      type="button"
                      className="btn danger sm"
                      onClick={() => setConfirmWorker(w)}
                    >
                      <Trash2 size={14} />
                    </button>
                  </div>
                </article>
              );
            })}
          </div>
        )}
      </section>

      {workerOpen && (
        <div
          className="modal-backdrop"
          onClick={() => !createWorker.isPending && setWorkerOpen(false)}
        >
          <div
            className="modal worker-modal"
            onClick={(e) => e.stopPropagation()}
          >
            <header className="modal-head worker-modal-head">
              <div className="worker-modal-title">
                <span className="worker-modal-icon" aria-hidden>
                  <Server size={20} />
                </span>
                <div>
                  <h3>افزودن سرور Worker</h3>
                  <p className="modal-sub">
                    فقط IP و یوزر/رمز SSH بده — نصب خودکار روی VPS انجام می‌شود
                  </p>
                </div>
              </div>
              <button
                type="button"
                className="modal-close"
                onClick={() => !createWorker.isPending && setWorkerOpen(false)}
                aria-label="بستن"
              >
                ×
              </button>
            </header>
            <div className="worker-modal-banner">
              <Sparkles size={16} aria-hidden />
              <p>
                ساخت و مصرف پنل‌ها روی این سرور اجرا می‌شود؛ اگر قطع شد، خودکار به
                پنل اصلی برمی‌گردد.
              </p>
            </div>
            <form
              className="worker-modal-form"
              onSubmit={(e: FormEvent) => {
                e.preventDefault();
                createWorker.mutate();
              }}
            >
              <div className="worker-modal-grid">
                <div className="field">
                  <label>نام نمایشی</label>
                  <input
                    required
                    minLength={2}
                    value={workerName}
                    onChange={(e) => setWorkerName(e.target.value)}
                    placeholder="مثلاً Worker اروپا"
                    disabled={createWorker.isPending}
                  />
                </div>
                <div className="field">
                  <label>IP سرور</label>
                  <input
                    required
                    dir="ltr"
                    value={workerHost}
                    onChange={(e) => setWorkerHost(e.target.value)}
                    placeholder="1.2.3.4"
                    disabled={createWorker.isPending}
                    autoComplete="off"
                  />
                </div>
                <div className="field">
                  <label>یوزر SSH</label>
                  <input
                    required
                    dir="ltr"
                    value={workerSshUser}
                    onChange={(e) => setWorkerSshUser(e.target.value)}
                    placeholder="root"
                    disabled={createWorker.isPending}
                    autoComplete="username"
                  />
                </div>
                <div className="field">
                  <label>رمز SSH</label>
                  <input
                    required
                    type="password"
                    dir="ltr"
                    value={workerSshPass}
                    onChange={(e) => setWorkerSshPass(e.target.value)}
                    disabled={createWorker.isPending}
                    autoComplete="new-password"
                  />
                  <p className="field-hint">ذخیره نمی‌شود — فقط برای نصب یک‌بار</p>
                </div>
                <div className="field">
                  <label>پورت SSH</label>
                  <input
                    dir="ltr"
                    value={workerSshPort}
                    onChange={(e) => setWorkerSshPort(e.target.value)}
                    disabled={createWorker.isPending}
                  />
                </div>
                <div className="field">
                  <label>پورت Worker</label>
                  <input
                    dir="ltr"
                    value={workerPort}
                    onChange={(e) => setWorkerPort(e.target.value)}
                    disabled={createWorker.isPending}
                  />
                </div>
              </div>
              <div className="field worker-modal-panels">
                <label>پنل‌هایی که به این سرور بروند</label>
                <p className="field-hint" style={{ marginTop: 0 }}>
                  تیک بزنید تا درخواست‌های همان پنل‌ها از این Worker برود — بعداً هم قابل تغییر است
                </p>
                <WorkerPanelPicker
                  panels={allPanels}
                  selected={workerPanelIds}
                  onChange={setWorkerPanelIds}
                  disabled={createWorker.isPending}
                  ownership={panelOwnership}
                />
              </div>
              {createWorker.isPending && (
                <p className="worker-modal-pending">
                  در حال نصب خودکار روی سرور… معمولاً ۲ تا ۵ دقیقه طول می‌کشد
                </p>
              )}
              {createWorker.isError && (
                <p className="error">{(createWorker.error as Error).message}</p>
              )}
              <footer className="modal-foot">
                <button
                  type="button"
                  className="btn ghost"
                  disabled={createWorker.isPending}
                  onClick={() => setWorkerOpen(false)}
                >
                  انصراف
                </button>
                <button
                  className="btn"
                  disabled={
                    createWorker.isPending ||
                    workerName.trim().length < 2 ||
                    !workerHost.trim() ||
                    !workerSshPass
                  }
                >
                  {createWorker.isPending ? "در حال نصب…" : "ساخت و نصب خودکار"}
                </button>
              </footer>
            </form>
          </div>
        </div>
      )}

      {reinstallWorker && (
        <div
          className="modal-backdrop"
          onClick={() => !reinstallMut.isPending && setReinstallWorker(null)}
        >
          <div className="modal" onClick={(e) => e.stopPropagation()}>
            <header className="modal-head">
              <div>
                <h3>نصب مجدد — {reinstallWorker.name}</h3>
                <p className="modal-sub" dir="ltr">
                  {reinstallWorker.ssh_user || "root"}@{reinstallWorker.ssh_host}
                </p>
              </div>
              <button
                type="button"
                className="modal-close"
                onClick={() => setReinstallWorker(null)}
                aria-label="بستن"
              >
                ×
              </button>
            </header>
            <div className="field">
              <label>رمز SSH</label>
              <input
                type="password"
                dir="ltr"
                value={reinstallPass}
                onChange={(e) => setReinstallPass(e.target.value)}
                disabled={reinstallMut.isPending}
                autoComplete="new-password"
              />
            </div>
            {reinstallMut.isPending && (
              <p className="muted">در حال نصب مجدد…</p>
            )}
            {reinstallMut.isError && (
              <p className="error">{(reinstallMut.error as Error).message}</p>
            )}
            <footer className="modal-foot">
              <button
                type="button"
                className="btn ghost"
                disabled={reinstallMut.isPending}
                onClick={() => setReinstallWorker(null)}
              >
                انصراف
              </button>
              <button
                type="button"
                className="btn"
                disabled={reinstallMut.isPending || !reinstallPass}
                onClick={() => reinstallMut.mutate()}
              >
                {reinstallMut.isPending ? "…" : "نصب مجدد"}
              </button>
            </footer>
          </div>
        </div>
      )}

      {editWorker && (
        <div
          className="modal-backdrop"
          onClick={() => !renameWorker.isPending && setEditWorker(null)}
        >
          <div className="modal" onClick={(e) => e.stopPropagation()}>
            <header className="modal-head">
              <div>
                <h3>ویرایش نام ورکر</h3>
                <p className="modal-sub" dir="ltr">
                  {editWorker.ssh_host || editWorker.base_url}
                </p>
              </div>
              <button
                type="button"
                className="modal-close"
                onClick={() => setEditWorker(null)}
                aria-label="بستن"
              >
                ×
              </button>
            </header>
            <div className="field">
              <label>نام نمایشی</label>
              <input
                required
                minLength={2}
                value={editWorkerName}
                onChange={(e) => setEditWorkerName(e.target.value)}
                disabled={renameWorker.isPending}
              />
            </div>
            {renameWorker.isError && (
              <p className="error">{(renameWorker.error as Error).message}</p>
            )}
            <footer className="modal-foot">
              <button
                type="button"
                className="btn ghost"
                disabled={renameWorker.isPending}
                onClick={() => setEditWorker(null)}
              >
                انصراف
              </button>
              <button
                type="button"
                className="btn"
                disabled={
                  renameWorker.isPending || editWorkerName.trim().length < 2
                }
                onClick={() =>
                  renameWorker.mutate({
                    id: editWorker.id,
                    name: editWorkerName.trim(),
                  })
                }
              >
                {renameWorker.isPending ? "…" : "ذخیره"}
              </button>
            </footer>
          </div>
        </div>
      )}

      {bulkWorkerOpen && (
        <div
          className="modal-backdrop"
          onClick={() =>
            !bulkCreateWorkers.isPending && setBulkWorkerOpen(false)
          }
        >
          <div
            className="modal worker-modal"
            onClick={(e) => e.stopPropagation()}
          >
            <header className="modal-head worker-modal-head">
              <div className="worker-modal-title">
                <span className="worker-modal-icon" aria-hidden>
                  <Server size={20} />
                </span>
                <div>
                  <h3>افزودن چند Worker</h3>
                  <p className="modal-sub">
                    هر خط یک سرور — بعد از نصب، پنل‌ها خودکار تقسیم می‌شوند
                  </p>
                </div>
              </div>
              <button
                type="button"
                className="modal-close"
                onClick={() => setBulkWorkerOpen(false)}
                aria-label="بستن"
              >
                ×
              </button>
            </header>
            <div className="field">
              <label>لیست سرورها</label>
              <textarea
                dir="ltr"
                rows={8}
                value={bulkWorkerText}
                onChange={(e) => setBulkWorkerText(e.target.value)}
                disabled={bulkCreateWorkers.isPending}
                placeholder={
                  "DE-Hetzner-P4|78.18.14.169|root|password\n" +
                  "FI-Hetzner-P4T|5.222.24.95|root|password\n" +
                  "FI-HostVDS|185.179.153.78|password"
                }
                style={{ fontFamily: "ui-monospace, monospace", width: "100%" }}
              />
              <p className="field-hint">
                فرمت: <code>نام|IP|یوزر|رمز</code> یا{" "}
                <code>نام|IP|رمز</code> یا <code>IP|رمز</code>
              </p>
            </div>
            {bulkCreateWorkers.isPending && (
              <p className="worker-modal-pending">
                در حال ساخت و نصب… نصب هر سرور ممکن است چند دقیقه طول بکشد
              </p>
            )}
            {bulkCreateWorkers.isError && (
              <p className="error">
                {(bulkCreateWorkers.error as Error).message}
              </p>
            )}
            <footer className="modal-foot">
              <button
                type="button"
                className="btn ghost"
                disabled={bulkCreateWorkers.isPending}
                onClick={() => setBulkWorkerOpen(false)}
              >
                انصراف
              </button>
              <button
                type="button"
                className="btn"
                disabled={
                  bulkCreateWorkers.isPending ||
                  parseBulkWorkerLines(bulkWorkerText).length < 1
                }
                onClick={() =>
                  bulkCreateWorkers.mutate(parseBulkWorkerLines(bulkWorkerText))
                }
              >
                {bulkCreateWorkers.isPending
                  ? "در حال نصب…"
                  : `ساخت ${toFaDigits(
                      parseBulkWorkerLines(bulkWorkerText).length
                    )} ورکر`}
              </button>
            </footer>
          </div>
        </div>
      )}

      {assignWorker && (
        <div
          className="modal-backdrop"
          onClick={() => !saveAssign.isPending && setAssignWorker(null)}
        >
          <div
            className="modal worker-modal"
            onClick={(e) => e.stopPropagation()}
          >
            <header className="modal-head worker-modal-head">
              <div className="worker-modal-title">
                <span className="worker-modal-icon" aria-hidden>
                  <Server size={20} />
                </span>
                <div>
                  <h3>تخصیص پنل — {assignWorker.name}</h3>
                  <p className="modal-sub">
                    تخصیص انحصاری — پنل انتخاب‌شده از ورکر دیگر برداشته می‌شود
                  </p>
                </div>
              </div>
              <button
                type="button"
                className="modal-close"
                onClick={() => setAssignWorker(null)}
                aria-label="بستن"
              >
                ×
              </button>
            </header>
            <div className="field worker-modal-panels" style={{ marginTop: 4 }}>
              <WorkerPanelPicker
                panels={allPanels}
                selected={workerPanelIds}
                onChange={setWorkerPanelIds}
                disabled={saveAssign.isPending}
                currentWorkerId={assignWorker.id}
                ownership={panelOwnership}
              />
            </div>
            {saveAssign.isError && (
              <p className="error">{(saveAssign.error as Error).message}</p>
            )}
            <footer className="modal-foot">
              <button
                type="button"
                className="btn ghost"
                disabled={saveAssign.isPending}
                onClick={() => setAssignWorker(null)}
              >
                انصراف
              </button>
              <button
                type="button"
                className="btn"
                disabled={saveAssign.isPending}
                onClick={() =>
                  saveAssign.mutate({
                    id: assignWorker.id,
                    panel_ids: workerPanelIds,
                  })
                }
              >
                {saveAssign.isPending ? "…" : "ذخیره تخصیص"}
              </button>
            </footer>
          </div>
        </div>
      )}

      {confirmWorker && (
        <div
          className="modal-backdrop"
          onClick={() => !removeWorker.isPending && setConfirmWorker(null)}
        >
          <div className="modal" onClick={(e) => e.stopPropagation()}>
            <header className="modal-head">
              <div>
                <h3>حذف Worker</h3>
                <p className="modal-sub">
                  «{confirmWorker.name}» حذف می‌شود و پنل‌هایش به سرور اصلی برمی‌گردند
                </p>
              </div>
              <button
                type="button"
                className="modal-close"
                onClick={() => setConfirmWorker(null)}
                aria-label="بستن"
              >
                ×
              </button>
            </header>
            {removeWorker.isError && (
              <p className="error">{(removeWorker.error as Error).message}</p>
            )}
            <footer className="modal-foot">
              <button
                type="button"
                className="btn ghost"
                disabled={removeWorker.isPending}
                onClick={() => setConfirmWorker(null)}
              >
                انصراف
              </button>
              <button
                type="button"
                className="btn danger"
                disabled={removeWorker.isPending}
                onClick={() => removeWorker.mutate(confirmWorker.id)}
              >
                {removeWorker.isPending ? "…" : "حذف"}
              </button>
            </footer>
          </div>
        </div>
      )}

    </div>
  );
}
