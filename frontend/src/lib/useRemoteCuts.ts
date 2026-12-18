import { useEffect, useRef } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "./api";

type RemovalProgress = {
  removing: number[];
  pending: { panel: number; group: number; count: number }[];
};

export function useRemoteCuts() {
  const qc = useQueryClient();
  const previous = useRef<number[]>([]);
  const query = useQuery({
    queryKey: ["remote-cuts"],
    queryFn: () => api<RemovalProgress>("/api/admin/remote-cuts"),
    refetchInterval: q => q.state.data?.pending.length || q.state.data?.removing.length ? 8_000 : 60_000,
  });
  useEffect(() => {
    if (!query.data) return;
    const ids = query.data.removing;
    if (previous.current.some(id => !ids.includes(id))) {
      void qc.invalidateQueries({ queryKey: ["panels"] });
      void qc.invalidateQueries({ queryKey: ["panel-categories"] });
    }
    previous.current = ids;
  }, [qc, query.data]);
  const groups = new Map<number, number>();
  const panels = new Map<number, number>();
  for (const row of query.data?.pending ?? []) {
    groups.set(row.group, (groups.get(row.group) ?? 0) + row.count);
    panels.set(row.panel, (panels.get(row.panel) ?? 0) + row.count);
  }
  return { groups, panels, removing: new Set(query.data?.removing), failed: query.isError };
}
