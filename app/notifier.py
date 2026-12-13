from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, List

import httpx
from py_vapid import Vapid
from pywebpush import WebPushException, webpush

from app.models import AlertOut, AlertSeverity, AlertState, SettingsModel
from app.storage import Database


class NotificationDispatcher:
    def __init__(self, db: Database) -> None:
        self.db = db

    def _format_text(self, alert: AlertOut, event_kind: str) -> Dict[str, str]:
        if event_kind == "resolved":
            prefix = "RESOLVED"
            emoji = "✅"
        elif alert.severity == AlertSeverity.CRITICAL:
            prefix = "CRITICAL"
            emoji = "🚨"
        elif alert.severity == AlertSeverity.WARNING:
            prefix = "WARNING"
            emoji = "⚠️"
        else:
            prefix = "INFO"
            emoji = "ℹ️"

        title = f"{emoji} [{prefix}] {alert.title}"
        body = f"{alert.panel_name}: {alert.message or alert.title}"
        return {"prefix": prefix, "emoji": emoji, "title": title, "body": body}

    def _send_single_webpush(
        self,
        endpoint: str,
        p256dh: str,
        auth: str,
        private_pem: str,
        payload_json: str,
    ) -> None:
        vapid = Vapid.from_pem(private_pem.encode("utf-8"))
        webpush(
            subscription_info={
                "endpoint": endpoint,
                "keys": {"p256dh": p256dh, "auth": auth},
            },
            data=payload_json,
            vapid_private_key=vapid,
            vapid_claims={"sub": "mailto:noc@sentinelnoc.local"},
            ttl=300,
        )

    async def _dispatch_webpush(
        self, title: str, body: str, severity: str, event_kind: str
    ) -> Dict[str, Any]:
        subs = self.db.list_push_subscriptions()
        if not subs:
            return {"configured": False, "sent": 0, "failed": 0}

        vapid_keys = self.db.get_or_create_vapid_keys()
        payload_json = json.dumps(
            {
                "title": title,
                "body": body,
                "severity": severity,
                "event": event_kind,
                "url": "/",
            }
        )

        sent = 0
        failed = 0
        for sub in subs:
            try:
                await asyncio.to_thread(
                    self._send_single_webpush,
                    sub.endpoint,
                    sub.p256dh,
                    sub.auth,
                    vapid_keys["private_pem"],
                    payload_json,
                )
                sent += 1
            except WebPushException as exc:
                status_code = getattr(getattr(exc, "response", None), "status_code", None)
                if status_code in (404, 410):
                    self.db.delete_push_subscription(sub.endpoint)
                failed += 1
            except Exception:
                failed += 1

        return {"configured": True, "sent": sent, "failed": failed}

    async def _dispatch_telegram(
        self, settings: SettingsModel, title: str, body: str
    ) -> Dict[str, Any]:
        token = settings.telegram_bot_token.strip()
        chat_id = settings.telegram_chat_id.strip()
        if not token or not chat_id:
            return {"configured": False}
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(
                url,
                json={"chat_id": chat_id, "text": f"{title}\n{body}"},
            )
            return {"configured": True, "ok": resp.is_success, "status": resp.status_code}

    async def _dispatch_custom_webhook(
        self, settings: SettingsModel, alert: AlertOut, event_kind: str
    ) -> Dict[str, Any]:
        url = settings.custom_webhook_url.strip()
        if not url:
            return {"configured": False}
        headers = {"Content-Type": "application/json"}
        secret = settings.custom_webhook_secret.strip()
        if secret:
            headers["X-Sentinel-Secret"] = secret
        payload = {
            "event": event_kind,
            "alert_id": alert.id,
            "panel_id": alert.panel_id,
            "panel_name": alert.panel_name,
            "source_type": alert.source_type,
            "severity": alert.severity.value,
            "state": alert.state.value,
            "title": alert.title,
            "message": alert.message,
            "details": alert.details,
            "updated_at": alert.updated_at,
        }
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(url, json=payload, headers=headers)
            return {"configured": True, "ok": resp.is_success, "status": resp.status_code}

    async def _dispatch_ntfy(
        self, settings: SettingsModel, title: str, body: str, severity: str, event_kind: str
    ) -> Dict[str, Any]:
        topic_url = settings.ntfy_topic_url.strip()
        if not topic_url:
            return {"configured": False}
        if event_kind == "resolved":
            priority = "default"
            tags = "white_check_mark"
        elif severity == "critical":
            priority = "urgent"
            tags = "rotating_light,skull"
        elif severity == "warning":
            priority = "high"
            tags = "warning"
        else:
            priority = "default"
            tags = "information_source"

        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(
                topic_url,
                content=body.encode("utf-8"),
                headers={
                    "Title": title.encode("ascii", errors="ignore").decode("ascii") or "SentinelNOC Alert",
                    "Priority": priority,
                    "Tags": tags,
                },
            )
            return {"configured": True, "ok": resp.is_success, "status": resp.status_code}

    async def _dispatch_custom_webhook(
        self, settings: SettingsModel, alert: AlertOut, event_kind: str
    ) -> Dict[str, Any]:
        url = settings.custom_webhook_url.strip()
        if not url:
            return {"configured": False}
        headers = {"Content-Type": "application/json"}
        secret = settings.custom_webhook_secret.strip()
        if secret:
            headers["X-Sentinel-Secret"] = secret
        payload = {
            "event": event_kind,
            "alert_id": alert.id,
            "panel_id": alert.panel_id,
            "panel_name": alert.panel_name,
            "source_type": alert.source_type,
            "severity": alert.severity.value,
            "state": alert.state.value,
            "title": alert.title,
            "message": alert.message,
            "details": alert.details,
            "updated_at": alert.updated_at,
        }
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(url, json=payload, headers=headers)
            return {"configured": True, "ok": resp.is_success, "status": resp.status_code}

    async def _dispatch_discord(
        self, settings: SettingsModel, title: str, body: str, severity: str, event_kind: str
    ) -> Dict[str, Any]:
        hook = settings.discord_webhook_url.strip()
        if not hook:
            return {"configured": False}
        color = 0x10B981 if event_kind == "resolved" else (0xEF4444 if severity == "critical" else 0xF59E0B)
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(
                hook,
                json={
                    "embeds": [
                        {
                            "title": title,
                            "description": body,
                            "color": color,
                        }
                    ]
                },
            )
            return {"configured": True, "ok": resp.is_success, "status": resp.status_code}

    async def _dispatch_custom_webhook(
        self, settings: SettingsModel, alert: AlertOut, event_kind: str
    ) -> Dict[str, Any]:
        url = settings.custom_webhook_url.strip()
        if not url:
            return {"configured": False}
        headers = {"Content-Type": "application/json"}
        secret = settings.custom_webhook_secret.strip()
        if secret:
            headers["X-Sentinel-Secret"] = secret
        payload = {
            "event": event_kind,
            "alert_id": alert.id,
            "panel_id": alert.panel_id,
            "panel_name": alert.panel_name,
            "source_type": alert.source_type,
            "severity": alert.severity.value,
            "state": alert.state.value,
            "title": alert.title,
            "message": alert.message,
            "details": alert.details,
            "updated_at": alert.updated_at,
        }
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(url, json=payload, headers=headers)
            return {"configured": True, "ok": resp.is_success, "status": resp.status_code}

    async def notify_alert(
        self, alert: AlertOut, event_kind: str = "triggered"
    ) -> Dict[str, Any]:
        settings = self.db.get_settings()
        if event_kind == "resolved" and not settings.notify_on_resolve:
            return {"skipped": "notify_on_resolve_disabled"}

        fmt = self._format_text(alert, event_kind)
        results = await asyncio.gather(
            self._dispatch_webpush(fmt["title"], fmt["body"], alert.severity.value, event_kind),
            self._dispatch_telegram(settings, fmt["title"], fmt["body"]),
            self._dispatch_ntfy(settings, fmt["title"], fmt["body"], alert.severity.value, event_kind),
            self._dispatch_discord(settings, fmt["title"], fmt["body"], alert.severity.value, event_kind),
            self._dispatch_custom_webhook(settings, alert, event_kind),
            return_exceptions=True,
        )
        names = ("web_push", "telegram", "ntfy", "discord", "custom_webhook")
        summary: Dict[str, Any] = {}
        for name, res in zip(names, results):
            if isinstance(res, Exception):
                summary[name] = {"ok": False, "error": str(res)}
            else:
                summary[name] = res
        return summary

    async def send_test_notification(self) -> Dict[str, Any]:
        dummy = AlertOut(
            id=0,
            panel_id=None,
            panel_name="SentinelNOC Mobile Test",
            source_type="test",
            dedup_key="test:mobile",
            severity=AlertSeverity.CRITICAL,
            state=AlertState.OPEN,
            title="Test Mobile Push Alert",
            message="Mobile notifications are connected and working!",
            details={},
            occurrence_count=1,
            created_at="",
            updated_at="",
        )
        return await self.notify_alert(dummy, event_kind="triggered")
