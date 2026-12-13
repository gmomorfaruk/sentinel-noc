from __future__ import annotations

import asyncio
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from app.models import (
    AlertOut,
    AlertSeverity,
    AlertState,
    CheckHistoryPoint,
    PanelCreate,
    PanelOut,
    PanelStatus,
    PanelType,
    PanelUpdate,
    PushSubscriptionIn,
    SettingsModel,
    WebhookIngest,
)
from app.monitor import MonitorEngine
from app.notifier import NotificationDispatcher
from app.storage import Database

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"


def create_app(db_path: str | Path | None = None, enable_monitor: bool = True) -> FastAPI:
    resolved_db = db_path or os.environ.get("DASHBOARD_DB_PATH") or (BASE_DIR / "data" / "monitor.db")
    db = Database(resolved_db)
    notifier = NotificationDispatcher(db)
    engine = MonitorEngine(db, notifier=notifier)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if enable_monitor:
            engine.start()
        try:
            yield
        finally:
            await engine.stop()

    app = FastAPI(title="SentinelNOC Central Dashboard", version="1.0.0", lifespan=lifespan)
    app.state.db = db
    app.state.notifier = notifier
    app.state.engine = engine

    # --- Dashboard UI & PWA Root Assets ---
    @app.get("/")
    async def index():
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/sw.js")
    async def service_worker():
        return FileResponse(
            STATIC_DIR / "sw.js",
            media_type="application/javascript",
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/manifest.webmanifest")
    async def web_manifest():
        return FileResponse(
            STATIC_DIR / "manifest.webmanifest",
            media_type="application/manifest+json",
        )

    # --- Summary & SSE ---
    @app.get("/api/overview")
    async def get_overview() -> Dict[str, Any]:
        panels = db.list_panels(mask_secrets=True)
        alerts = db.list_alerts(limit=200)
        open_alerts = [a for a in alerts if a.state == AlertState.OPEN]
        ack_alerts = [a for a in alerts if a.state == AlertState.ACKNOWLEDGED]
        counts = {
            "total_panels": len(panels),
            "up": sum(1 for p in panels if p.status == PanelStatus.UP),
            "warning": sum(1 for p in panels if p.status == PanelStatus.WARNING),
            "down": sum(1 for p in panels if p.status == PanelStatus.DOWN),
            "paused": sum(1 for p in panels if p.status == PanelStatus.PAUSED),
            "open_alerts": len(open_alerts),
            "critical_open": sum(1 for a in open_alerts if a.severity == AlertSeverity.CRITICAL),
            "warning_open": sum(1 for a in open_alerts if a.severity == AlertSeverity.WARNING),
            "acknowledged_alerts": len(ack_alerts),
        }
        return {
            "counts": counts,
            "panels": [p.model_dump() for p in panels],
            "alerts": [a.model_dump() for a in alerts],
            "settings": db.get_settings().model_dump(),
        }

    @app.get("/api/events")
    async def sse_events(request: Request):
        queue = engine.subscribe()

        async def event_stream():
            try:
                # Send initial heartbeat/connected event
                yield f"data: {json.dumps({'event': 'connected', 'data': {'ok': True}})}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        msg = await asyncio.wait_for(queue.get(), timeout=15.0)
                        yield f"data: {msg}\n\n"
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                engine.unsubscribe(queue)

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # --- Panels CRUD ---
    @app.get("/api/panels", response_model=List[PanelOut])
    async def list_panels():
        return db.list_panels(mask_secrets=True)

    @app.post("/api/panels", response_model=PanelOut, status_code=201)
    async def create_panel(payload: PanelCreate):
        panel = db.create_panel(payload)
        await engine.broadcast("panel_created", panel.model_dump())
        if panel.enabled and panel.panel_type != PanelType.WEBHOOK:
            asyncio.create_task(engine.check_panel_now(panel.id))
        return panel

    @app.put("/api/panels/{panel_id}", response_model=PanelOut)
    async def update_panel(panel_id: int, payload: PanelUpdate):
        updated = db.update_panel(panel_id, payload)
        if not updated:
            raise HTTPException(status_code=404, detail="Panel not found")
        await engine.broadcast("panel_updated", updated.model_dump())
        if updated.enabled and updated.panel_type != PanelType.WEBHOOK:
            asyncio.create_task(engine.check_panel_now(updated.id))
        return updated

    @app.delete("/api/panels/{panel_id}")
    async def delete_panel(panel_id: int):
        resolved = db.resolve_alerts_by_prefix(f"panel:{panel_id}:")
        for r in resolved:
            await engine.broadcast("alert_resolved", r.model_dump())
        ok = db.delete_panel(panel_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Panel not found")
        await engine.broadcast("panel_deleted", {"id": panel_id})
        return {"deleted": True, "id": panel_id}

    @app.post("/api/panels/{panel_id}/check", response_model=PanelOut)
    async def check_panel_now(panel_id: int):
        panel = await engine.check_panel_now(panel_id)
        if not panel:
            raise HTTPException(status_code=404, detail="Panel not found")
        return panel

    @app.post("/api/panels/check-all")
    async def check_all_panels():
        panels = [
            p for p in db.list_panels(mask_secrets=False)
            if p.enabled and p.panel_type != PanelType.WEBHOOK
        ]
        await asyncio.gather(*(engine.execute_panel_check(p) for p in panels))
        return {"checked": len(panels)}

    @app.get("/api/panels/{panel_id}/history", response_model=List[CheckHistoryPoint])
    async def panel_history(panel_id: int, limit: int = Query(default=40, ge=1, le=200)):
        if not db.get_panel(panel_id):
            raise HTTPException(status_code=404, detail="Panel not found")
        return db.get_panel_history(panel_id, limit=limit)

    # --- Alerts ---
    @app.get("/api/alerts", response_model=List[AlertOut])
    async def list_alerts(state: Optional[AlertState] = None):
        return db.list_alerts(state=state)

    @app.post("/api/alerts/{alert_id}/acknowledge", response_model=AlertOut)
    async def acknowledge_alert(alert_id: int):
        alert = db.acknowledge_alert(alert_id)
        if not alert:
            raise HTTPException(status_code=404, detail="Alert not found")
        await engine.broadcast("alert_acknowledged", alert.model_dump())
        return alert

    @app.post("/api/alerts/acknowledge-all")
    async def acknowledge_all_alerts():
        count = db.acknowledge_all_open()
        await engine.broadcast("alerts_bulk_acknowledged", {"count": count})
        return {"acknowledged": count}

    @app.post("/api/alerts/{alert_id}/resolve", response_model=AlertOut)
    async def resolve_alert(alert_id: int):
        alert = db.resolve_alert(alert_id)
        if not alert:
            raise HTTPException(status_code=404, detail="Alert not found")
        await engine.broadcast("alert_resolved", alert.model_dump())
        return alert

    @app.delete("/api/alerts/resolved")
    async def clear_resolved():
        count = db.clear_resolved_alerts()
        await engine.broadcast("alerts_cleared", {"count": count})
        return {"deleted": count}

    # --- Test / Simulation endpoint (clearly marked as test incident) ---
    @app.post("/api/alerts/simulate")
    async def simulate_alert(severity: AlertSeverity = AlertSeverity.CRITICAL):
        title = (
            "TEST CRITICAL OUTAGE: Simulated Server Down"
            if severity == AlertSeverity.CRITICAL
            else "TEST WARNING: Simulated High Disk Usage (88%)"
        )
        alert, is_new = db.upsert_active_alert(
            panel_id=None,
            panel_name="Simulation Probe",
            source_type="test",
            dedup_key=f"test:sim:{severity.value}",
            severity=severity,
            title=title,
            message="This is a simulated alert triggered from the dashboard to verify sound and notification behavior.",
            details={"simulated": True},
        )
        await engine.broadcast("alert_triggered" if is_new else "alert_updated", alert.model_dump())
        if is_new:
            engine._fire_notify(alert, "triggered")
        return alert

    # --- Webhooks ---
    def _verify_webhook_secret(secret_header: Optional[str], query_secret: Optional[str]) -> None:
        configured = db.get_settings().webhook_secret.strip()
        if not configured:
            return
        provided = (secret_header or query_secret or "").strip()
        if provided != configured:
            raise HTTPException(status_code=401, detail="Invalid webhook secret")

    @app.post("/api/webhooks/ingest")
    async def ingest_generic_webhook(
        payload: WebhookIngest,
        x_webhook_secret: Optional[str] = Header(default=None),
        secret: Optional[str] = Query(default=None),
    ):
        _verify_webhook_secret(x_webhook_secret, secret)
        return await engine.ingest_webhook(payload, slug=None)

    @app.post("/api/webhooks/{slug}")
    async def ingest_slug_webhook(
        slug: str,
        payload: WebhookIngest,
        x_webhook_secret: Optional[str] = Header(default=None),
        secret: Optional[str] = Query(default=None),
    ):
        _verify_webhook_secret(x_webhook_secret, secret)
        return await engine.ingest_webhook(payload, slug=slug)

    # --- Settings ---
    @app.get("/api/settings", response_model=SettingsModel)
    async def get_settings():
        return db.get_settings()

    @app.put("/api/settings", response_model=SettingsModel)
    async def update_settings(payload: SettingsModel):
        saved = db.save_settings(payload)
        await engine.broadcast("settings_updated", saved.model_dump())
        return saved

    # --- Mobile Push & External Notification Channels ---
    @app.get("/api/push/public-key")
    async def get_push_public_key():
        keys = db.get_or_create_vapid_keys()
        subs = db.list_push_subscriptions()
        return {"public_key": keys["public_key"], "subscribers_count": len(subs)}

    @app.post("/api/push/subscribe")
    async def subscribe_push(payload: PushSubscriptionIn, request: Request):
        if not payload.user_agent:
            payload.user_agent = request.headers.get("user-agent", "")[:300]
        try:
            sub = db.save_push_subscription(payload)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return {"subscribed": True, "id": sub.id, "subscribers_count": len(db.list_push_subscriptions())}

    @app.delete("/api/push/subscribe")
    async def unsubscribe_push(endpoint: str = Query(..., min_length=10)):
        removed = db.delete_push_subscription(endpoint)
        return {"unsubscribed": removed, "subscribers_count": len(db.list_push_subscriptions())}

    @app.post("/api/notifications/test")
    async def test_notifications():
        return await notifier.send_test_notification()

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    return app


app = create_app()
