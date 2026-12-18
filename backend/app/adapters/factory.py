from app.adapters.astra import AstraAdapter
from app.adapters.base import AdapterResult, BasePanelAdapter
from app.adapters.guard import GuardAdapter
from app.adapters.marzban import MarzbanAdapter
from app.adapters.pasarguard import PasarGuardAdapter
from app.adapters.rebecca import RebeccaAdapter
from app.adapters.sanaei import SanaeiAdapter
from app.models.panel import Panel, PanelType

_ADAPTERS = {
    PanelType.marzban: MarzbanAdapter,
    PanelType.pasarguard: PasarGuardAdapter,
    PanelType.rebecca: RebeccaAdapter,
    PanelType.guard: GuardAdapter,
    PanelType.sanaei: SanaeiAdapter,
    PanelType.astra: AstraAdapter,
}


def _build_local(panel: Panel) -> BasePanelAdapter:
    cls = _ADAPTERS.get(panel.type)
    if not cls:
        raise ValueError(f"Unsupported panel type: {panel.type}")
    meta = dict(panel.meta or {})
    # Astra adapter resolves the panel row by id
    meta["panel_id"] = int(panel.id) if panel.id is not None else meta.get("panel_id")
    token = panel.api_token or str(meta.get("node_token") or "") or None
    return cls(
        base_url=panel.base_url,
        username=panel.username,
        password=panel.password,
        api_token=token,
        meta=meta,
    )


class _DeferredDeletion:
    """A missing lease is a retryable failure, never permission to use master."""

    async def delete_user(self, username, remote_id=None) -> AdapterResult:
        return AdapterResult(success=False, error="worker route unavailable")

    async def probe_group_cut(self, name: str) -> AdapterResult:
        return AdapterResult(success=False, error="worker route unavailable")

    async def modify_user(self, payload) -> AdapterResult:
        return AdapterResult(success=False, error="worker route unavailable")

    async def close(self) -> None:
        pass


def get_adapter(panel: Panel, *, for_delete: bool = False) -> BasePanelAdapter:
    """Return local adapter, or worker-routed proxy with local failover.

    Astra node panels always run on master (need local DB / xray) — never Worker.
    """
    if panel.type == PanelType.astra:
        return _build_local(panel)
    local = _DeferredDeletion() if for_delete else _build_local(panel)
    wid = getattr(panel, "worker_id", None)
    if not wid:
        return local
    try:
        from app.services.worker_client import (
            WorkerRoutedAdapter,
            lookup_worker_route,
            seed_worker_route_from_row,
        )

        route = lookup_worker_route(int(wid))
        if route is None:
            # Relationship may be loaded — seed route from ORM worker row
            worker = getattr(panel, "__dict__", {}).get("worker")
            if worker is not None and seed_worker_route_from_row(worker):
                route = lookup_worker_route(int(wid))
        if route is None:
            return local
        base_url, token = route
        proxy = WorkerRoutedAdapter(
            panel,
            local,
            worker_id=int(wid),
            worker_base_url=base_url,
            worker_token=token,
        )
        proxy.require_worker = for_delete
        return proxy  # type: ignore[return-value]
    except Exception:  # noqa: BLE001
        return local
