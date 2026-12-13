from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Dict, List, Optional, Set

from app.connectors import CheckOutcome, run_panel_check
from app.models import (
    AlertOut,
    AlertSeverity,
    PanelOut,
    PanelStatus,
    PanelType,
    WebhookIngest,
)
from app.notifier import NotificationDispatcher
from app.storage import Database


class MonitorEngine:
    def __init__(
        self, db: Database, notifier: Optional[NotificationDispatcher] = None
    ) -> None:
        self.db = db
        self.notifier = notifier or NotificationDispatcher(db)
        self._subscribers: Set[asyncio.Queue[str]] = set()
        self._last_run: Dict[int, float] = {}
        self._in_flight: Set[int] = set()
        self._task: Optional[asyncio.Task[None]] = None
        self._stop_event = asyncio.Event()
        self._sem = asyncio.Semaphore(12)

    def _fire_notify(self, alert: AlertOut, event_kind: str) -> None:
        async def _runner() -> None:
            try:
                await self.notifier.notify_alert(alert, event_kind=event_kind)
            except Exception:
                pass

        try:
            asyncio.create_task(_runner())
        except RuntimeError:
            pass

    def subscribe(self) -> asyncio.Queue[str]:
        q: asyncio.Queue[str] = asyncio.Queue(maxsize=200)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[str]) -> None:
        self._subscribers.discard(q)

    async def broadcast(self, event_type: str, payload: Any) -> None:
        msg = json.dumps({"event": event_type, "data": payload})
        dead: List[asyncio.Queue[str]] = []
        for q in list(self._subscribers):
            try:
                q.put_nowait(msg)
            except asyncio.QueueFull:
                dead.append(q)
        for q in dead:
            self._subscribers.discard(q)

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._loop(), name="sentinel-monitor-loop")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.run_due_checks()
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                continue

    async def run_due_checks(self) -> None:
        now_mono = time.monotonic()
        panels = self.db.list_panels(mask_secrets=False)
        due: List[PanelOut] = []
        for p in panels:
            if not p.enabled or p.panel_type == PanelType.WEBHOOK:
                continue
            if p.id in self._in_flight:
                continue
            last = self._last_run.get(p.id, 0.0)
            if (now_mono - last) >= p.interval_seconds:
                due.append(p)
        if due:
            await asyncio.gather(*(self.execute_panel_check(p) for p in due))

    async def execute_panel_check(self, panel: PanelOut) -> Optional[CheckOutcome]:
        if panel.id in self._in_flight:
            return None
        self._in_flight.add(panel.id)
        self._last_run[panel.id] = time.monotonic()
        try:
            async with self._sem:
                settings = self.db.get_settings()
                outcome = await run_panel_check(panel, settings)

            self.db.record_check_result(
                panel_id=panel.id,
                status=outcome.status,
                latency_ms=outcome.latency_ms,
                error=outcome.error,
                metrics=outcome.metrics,
                ssl_days_remaining=outcome.ssl_days_remaining,
            )

            prefix = f"panel:{panel.id}:"
            active_keys: Set[str] = set()
            for issue in outcome.issues:
                dedup_key = f"{prefix}{issue.dedup_suffix}"
                active_keys.add(dedup_key)
                alert, is_new_or_escalated = self.db.upsert_active_alert(
                    panel_id=panel.id,
                    panel_name=panel.name,
                    source_type=panel.panel_type.value,
                    dedup_key=dedup_key,
                    severity=issue.severity,
                    title=issue.title,
                    message=issue.message,
                    details=issue.details,
                )
                if is_new_or_escalated:
                    await self.broadcast("alert_triggered", alert.model_dump())
                    self._fire_notify(alert, "triggered")
                else:
                    await self.broadcast("alert_updated", alert.model_dump())

            resolved_alerts = self.db.resolve_alerts_by_prefix(
                prefix, keep_dedup_keys=active_keys
            )
            for r_alert in resolved_alerts:
                await self.broadcast("alert_resolved", r_alert.model_dump())
                self._fire_notify(r_alert, "resolved")

            updated_panel = self.db.get_panel(panel.id, mask_secrets=True)
            if updated_panel:
                await self.broadcast("panel_checked", updated_panel.model_dump())
            return outcome
        finally:
            self._in_flight.discard(panel.id)

    async def check_panel_now(self, panel_id: int) -> Optional[PanelOut]:
        panel = self.db.get_panel(panel_id, mask_secrets=False)
        if not panel:
            return None
        await self.execute_panel_check(panel)
        return self.db.get_panel(panel_id, mask_secrets=True)

    async def ingest_webhook(
        self, payload: WebhookIngest, slug: Optional[str] = None
    ) -> Dict[str, Any]:
        linked_panel: Optional[PanelOut] = None
        if slug:
            linked_panel = self.db.find_panel_by_webhook_slug(slug)

        panel_id = linked_panel.id if linked_panel else None
        panel_name = payload.panel_name or (linked_panel.name if linked_panel else (slug or "External Webhook"))
        dedup_key = payload.dedup_key or f"webhook:{slug or panel_name}:{payload.title}"
        norm_status = payload.status.strip().lower()

        if norm_status in ("up", "ok", "resolved", "healthy", "recovered"):
            resolved = self.db.resolve_alerts_by_prefix(dedup_key, keep_dedup_keys=set())
            if not resolved and slug and linked_panel:
                resolved = self.db.resolve_alerts_by_prefix(
                    f"webhook:{slug}:", keep_dedup_keys=set()
                )
            for a in resolved:
                await self.broadcast("alert_resolved", a.model_dump())
                self._fire_notify(a, "resolved")
            if linked_panel:
                self.db.record_check_result(
                    panel_id=linked_panel.id,
                    status=PanelStatus.UP,
                    latency_ms=0.0,
                    error=None,
                    metrics={"last_webhook": payload.model_dump()},
                )
                refreshed = self.db.get_panel(linked_panel.id, mask_secrets=True)
                if refreshed:
                    await self.broadcast("panel_checked", refreshed.model_dump())
            return {"action": "resolved", "resolved_count": len(resolved)}

        severity = payload.severity
        if norm_status in ("down", "critical", "outage", "fatal"):
            severity = AlertSeverity.CRITICAL
        elif norm_status in ("warning", "degraded", "warn"):
            severity = AlertSeverity.WARNING

        alert, is_new = self.db.upsert_active_alert(
            panel_id=panel_id,
            panel_name=panel_name,
            source_type="webhook",
            dedup_key=dedup_key,
            severity=severity,
            title=payload.title,
            message=payload.message or f"Webhook reported {norm_status} for {panel_name}",
            details=payload.details,
        )
        if linked_panel:
            p_status = (
                PanelStatus.DOWN
                if severity == AlertSeverity.CRITICAL
                else PanelStatus.WARNING
            )
            self.db.record_check_result(
                panel_id=linked_panel.id,
                status=p_status,
                latency_ms=0.0,
                error=payload.title,
                metrics={"last_webhook": payload.model_dump()},
            )
            refreshed = self.db.get_panel(linked_panel.id, mask_secrets=True)
            if refreshed:
                await self.broadcast("panel_checked", refreshed.model_dump())

        await self.broadcast(
            "alert_triggered" if is_new else "alert_updated", alert.model_dump()
        )
        if is_new:
            self._fire_notify(alert, "triggered")
        return {"action": "alerted", "alert": alert.model_dump(), "is_new": is_new}
