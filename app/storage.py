from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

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
    PushSubscriptionOut,
    SettingsModel,
)

SECRET_CONFIG_KEYS = {"api_key", "api_pass", "api_token", "password", "auth_header", "secret"}
MASK_SENTINEL = "••••••••"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def mask_config_secrets(config: Dict[str, Any]) -> Dict[str, Any]:
    masked = {}
    for k, v in (config or {}).items():
        if k in SECRET_CONFIG_KEYS and isinstance(v, str) and v:
            masked[k] = MASK_SENTINEL
        else:
            masked[k] = v
    return masked


def merge_config_preserving_secrets(
    existing: Dict[str, Any], incoming: Dict[str, Any]
) -> Dict[str, Any]:
    merged = dict(incoming or {})
    for k in SECRET_CONFIG_KEYS:
        if merged.get(k) == MASK_SENTINEL and k in existing:
            merged[k] = existing[k]
    return merged


class Database:
    def __init__(self, db_path: str | Path = "data/monitor.db") -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS panels (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    panel_type TEXT NOT NULL,
                    url TEXT NOT NULL DEFAULT '',
                    group_name TEXT NOT NULL DEFAULT 'Production',
                    interval_seconds INTEGER NOT NULL DEFAULT 30,
                    timeout_seconds INTEGER NOT NULL DEFAULT 10,
                    verify_ssl INTEGER NOT NULL DEFAULT 0,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    config_json TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'unknown',
                    last_checked_at TEXT,
                    last_latency_ms REAL,
                    last_error TEXT,
                    last_metrics_json TEXT NOT NULL DEFAULT '{}',
                    ssl_days_remaining INTEGER,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS check_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    panel_id INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    latency_ms REAL,
                    error TEXT,
                    metrics_json TEXT NOT NULL DEFAULT '{}',
                    checked_at TEXT NOT NULL,
                    FOREIGN KEY(panel_id) REFERENCES panels(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_check_history_panel_time
                    ON check_history(panel_id, checked_at DESC);

                CREATE TABLE IF NOT EXISTS alerts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    panel_id INTEGER,
                    panel_name TEXT NOT NULL,
                    source_type TEXT NOT NULL,
                    dedup_key TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'open',
                    title TEXT NOT NULL,
                    message TEXT NOT NULL DEFAULT '',
                    details_json TEXT NOT NULL DEFAULT '{}',
                    occurrence_count INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    acknowledged_at TEXT,
                    resolved_at TEXT,
                    FOREIGN KEY(panel_id) REFERENCES panels(id) ON DELETE SET NULL
                );

                CREATE INDEX IF NOT EXISTS idx_alerts_state_sev
                    ON alerts(state, severity, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_alerts_dedup
                    ON alerts(dedup_key, state);

                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS push_subscriptions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    endpoint TEXT NOT NULL UNIQUE,
                    p256dh TEXT NOT NULL,
                    auth TEXT NOT NULL,
                    user_agent TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                """
            )

    def _row_to_panel(self, row: sqlite3.Row, mask_secrets: bool = True) -> PanelOut:
        cfg = json.loads(row["config_json"] or "{}")
        if mask_secrets:
            cfg = mask_config_secrets(cfg)
        metrics = json.loads(row["last_metrics_json"] or "{}")
        return PanelOut(
            id=row["id"],
            name=row["name"],
            panel_type=PanelType(row["panel_type"]),
            url=row["url"],
            group_name=row["group_name"],
            interval_seconds=row["interval_seconds"],
            timeout_seconds=row["timeout_seconds"],
            verify_ssl=bool(row["verify_ssl"]),
            enabled=bool(row["enabled"]),
            config=cfg,
            status=PanelStatus(row["status"]),
            last_checked_at=row["last_checked_at"],
            last_latency_ms=row["last_latency_ms"],
            last_error=row["last_error"],
            last_metrics=metrics,
            ssl_days_remaining=row["ssl_days_remaining"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def _row_to_alert(self, row: sqlite3.Row) -> AlertOut:
        return AlertOut(
            id=row["id"],
            panel_id=row["panel_id"],
            panel_name=row["panel_name"],
            source_type=row["source_type"],
            dedup_key=row["dedup_key"],
            severity=AlertSeverity(row["severity"]),
            state=AlertState(row["state"]),
            title=row["title"],
            message=row["message"],
            details=json.loads(row["details_json"] or "{}"),
            occurrence_count=row["occurrence_count"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            acknowledged_at=row["acknowledged_at"],
            resolved_at=row["resolved_at"],
        )

    # --- Panels CRUD ---
    def list_panels(self, mask_secrets: bool = True) -> List[PanelOut]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM panels ORDER BY group_name ASC, id ASC"
            ).fetchall()
            return [self._row_to_panel(r, mask_secrets=mask_secrets) for r in rows]

    def get_panel(self, panel_id: int, mask_secrets: bool = True) -> Optional[PanelOut]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM panels WHERE id = ?", (panel_id,)).fetchone()
            if not row:
                return None
            return self._row_to_panel(row, mask_secrets=mask_secrets)

    def find_panel_by_webhook_slug(self, slug: str) -> Optional[PanelOut]:
        panels = self.list_panels(mask_secrets=False)
        for p in panels:
            if p.panel_type == PanelType.WEBHOOK and p.config.get("slug") == slug:
                return p
        return None

    def create_panel(self, data: PanelCreate) -> PanelOut:
        now = utc_now_iso()
        initial_status = PanelStatus.PAUSED.value if not data.enabled else PanelStatus.UNKNOWN.value
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO panels (
                    name, panel_type, url, group_name, interval_seconds, timeout_seconds,
                    verify_ssl, enabled, config_json, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    data.name.strip(),
                    data.panel_type.value,
                    data.url.strip(),
                    data.group_name.strip() or "Production",
                    data.interval_seconds,
                    data.timeout_seconds,
                    1 if data.verify_ssl else 0,
                    1 if data.enabled else 0,
                    json.dumps(data.config or {}),
                    initial_status,
                    now,
                    now,
                ),
            )
            panel_id = cur.lastrowid
        panel = self.get_panel(panel_id, mask_secrets=True)
        assert panel is not None
        return panel

    def update_panel(self, panel_id: int, data: PanelUpdate) -> Optional[PanelOut]:
        existing = self.get_panel(panel_id, mask_secrets=False)
        if not existing:
            return None

        name = data.name.strip() if data.name is not None else existing.name
        panel_type = data.panel_type.value if data.panel_type is not None else existing.panel_type.value
        url = data.url.strip() if data.url is not None else existing.url
        group_name = data.group_name.strip() if data.group_name is not None else existing.group_name
        interval_seconds = data.interval_seconds if data.interval_seconds is not None else existing.interval_seconds
        timeout_seconds = data.timeout_seconds if data.timeout_seconds is not None else existing.timeout_seconds
        verify_ssl = data.verify_ssl if data.verify_ssl is not None else existing.verify_ssl
        enabled = data.enabled if data.enabled is not None else existing.enabled
        config = (
            merge_config_preserving_secrets(existing.config, data.config)
            if data.config is not None
            else existing.config
        )
        status = existing.status.value
        if data.enabled is not None:
            if not enabled:
                status = PanelStatus.PAUSED.value
            elif existing.status == PanelStatus.PAUSED:
                status = PanelStatus.UNKNOWN.value

        now = utc_now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE panels SET
                    name = ?, panel_type = ?, url = ?, group_name = ?,
                    interval_seconds = ?, timeout_seconds = ?, verify_ssl = ?,
                    enabled = ?, config_json = ?, status = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    name,
                    panel_type,
                    url,
                    group_name,
                    interval_seconds,
                    timeout_seconds,
                    1 if verify_ssl else 0,
                    1 if enabled else 0,
                    json.dumps(config),
                    status,
                    now,
                    panel_id,
                ),
            )
        return self.get_panel(panel_id, mask_secrets=True)

    def delete_panel(self, panel_id: int) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM panels WHERE id = ?", (panel_id,))
            return cur.rowcount > 0

    def record_check_result(
        self,
        panel_id: int,
        status: PanelStatus,
        latency_ms: Optional[float],
        error: Optional[str],
        metrics: Dict[str, Any],
        ssl_days_remaining: Optional[int] = None,
    ) -> None:
        now = utc_now_iso()
        metrics_json = json.dumps(metrics or {})
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE panels SET
                    status = ?, last_checked_at = ?, last_latency_ms = ?,
                    last_error = ?, last_metrics_json = ?, ssl_days_remaining = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    status.value,
                    now,
                    latency_ms,
                    error,
                    metrics_json,
                    ssl_days_remaining,
                    now,
                    panel_id,
                ),
            )
            conn.execute(
                """
                INSERT INTO check_history (panel_id, status, latency_ms, error, metrics_json, checked_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (panel_id, status.value, latency_ms, error, metrics_json, now),
            )
            # Keep last 200 history points per panel
            conn.execute(
                """
                DELETE FROM check_history
                WHERE panel_id = ? AND id NOT IN (
                    SELECT id FROM check_history WHERE panel_id = ? ORDER BY id DESC LIMIT 200
                )
                """,
                (panel_id, panel_id),
            )

    def get_panel_history(self, panel_id: int, limit: int = 50) -> List[CheckHistoryPoint]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM check_history
                WHERE panel_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (panel_id, limit),
            ).fetchall()
            points = [
                CheckHistoryPoint(
                    id=r["id"],
                    panel_id=r["panel_id"],
                    status=PanelStatus(r["status"]),
                    latency_ms=r["latency_ms"],
                    error=r["error"],
                    metrics=json.loads(r["metrics_json"] or "{}"),
                    checked_at=r["checked_at"],
                )
                for r in rows
            ]
            points.reverse()
            return points

    # --- Alerts ---
    def list_alerts(
        self, state: Optional[AlertState] = None, limit: int = 200
    ) -> List[AlertOut]:
        with self._lock, self._connect() as conn:
            if state is not None:
                rows = conn.execute(
                    "SELECT * FROM alerts WHERE state = ? ORDER BY id DESC LIMIT ?",
                    (state.value, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM alerts ORDER BY CASE state WHEN 'open' THEN 0 WHEN 'acknowledged' THEN 1 ELSE 2 END, id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [self._row_to_alert(r) for r in rows]

    def upsert_active_alert(
        self,
        *,
        panel_id: Optional[int],
        panel_name: str,
        source_type: str,
        dedup_key: str,
        severity: AlertSeverity,
        title: str,
        message: str,
        details: Optional[Dict[str, Any]] = None,
    ) -> Tuple[AlertOut, bool]:
        """Creates a new open alert or updates an existing open/acknowledged alert with the same dedup_key.
        Returns (alert, is_new_or_escalated).
        """
        now = utc_now_iso()
        details_json = json.dumps(details or {})
        with self._lock, self._connect() as conn:
            existing = conn.execute(
                """
                SELECT * FROM alerts
                WHERE dedup_key = ? AND state IN ('open', 'acknowledged')
                ORDER BY id DESC LIMIT 1
                """,
                (dedup_key,),
            ).fetchone()

            if existing:
                old_sev = existing["severity"]
                escalated = old_sev != AlertSeverity.CRITICAL.value and severity == AlertSeverity.CRITICAL
                new_state = AlertState.OPEN.value if escalated else existing["state"]
                ack_at = None if escalated else existing["acknowledged_at"]
                conn.execute(
                    """
                    UPDATE alerts SET
                        severity = ?, state = ?, title = ?, message = ?,
                        details_json = ?, occurrence_count = occurrence_count + 1,
                        updated_at = ?, acknowledged_at = ?
                    WHERE id = ?
                    """,
                    (
                        severity.value,
                        new_state,
                        title,
                        message,
                        details_json,
                        now,
                        ack_at,
                        existing["id"],
                    ),
                )
                row = conn.execute("SELECT * FROM alerts WHERE id = ?", (existing["id"],)).fetchone()
                return self._row_to_alert(row), escalated

            cur = conn.execute(
                """
                INSERT INTO alerts (
                    panel_id, panel_name, source_type, dedup_key, severity, state,
                    title, message, details_json, occurrence_count, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'open', ?, ?, ?, 1, ?, ?)
                """,
                (
                    panel_id,
                    panel_name,
                    source_type,
                    dedup_key,
                    severity.value,
                    title,
                    message,
                    details_json,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM alerts WHERE id = ?", (cur.lastrowid,)).fetchone()
            return self._row_to_alert(row), True

    def acknowledge_alert(self, alert_id: int) -> Optional[AlertOut]:
        now = utc_now_iso()
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM alerts WHERE id = ?", (alert_id,)).fetchone()
            if not row:
                return None
            if row["state"] == AlertState.RESOLVED.value:
                return self._row_to_alert(row)
            conn.execute(
                """
                UPDATE alerts SET state = 'acknowledged', acknowledged_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (now, now, alert_id),
            )
            updated = conn.execute("SELECT * FROM alerts WHERE id = ?", (alert_id,)).fetchone()
            return self._row_to_alert(updated)

    def acknowledge_all_open(self) -> int:
        now = utc_now_iso()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE alerts SET state = 'acknowledged', acknowledged_at = ?, updated_at = ?
                WHERE state = 'open'
                """,
                (now, now),
            )
            return cur.rowcount

    def resolve_alert(self, alert_id: int) -> Optional[AlertOut]:
        now = utc_now_iso()
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM alerts WHERE id = ?", (alert_id,)).fetchone()
            if not row:
                return None
            conn.execute(
                """
                UPDATE alerts SET state = 'resolved', resolved_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (now, now, alert_id),
            )
            updated = conn.execute("SELECT * FROM alerts WHERE id = ?", (alert_id,)).fetchone()
            return self._row_to_alert(updated)

    def resolve_alerts_by_prefix(
        self, prefix: str, keep_dedup_keys: Optional[set[str]] = None
    ) -> List[AlertOut]:
        """Resolves open/acknowledged alerts matching `dedup_key LIKE prefix%` except those in keep_dedup_keys."""
        now = utc_now_iso()
        resolved: List[AlertOut] = []
        keep = keep_dedup_keys or set()
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM alerts
                WHERE dedup_key LIKE ? AND state IN ('open', 'acknowledged')
                """,
                (f"{prefix}%",),
            ).fetchall()
            for r in rows:
                if r["dedup_key"] in keep:
                    continue
                conn.execute(
                    """
                    UPDATE alerts SET state = 'resolved', resolved_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (now, now, r["id"]),
                )
                updated = conn.execute("SELECT * FROM alerts WHERE id = ?", (r["id"],)).fetchone()
                resolved.append(self._row_to_alert(updated))
        return resolved

    def clear_resolved_alerts(self) -> int:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM alerts WHERE state = 'resolved'")
            return cur.rowcount

    # --- Settings ---
    def get_settings(self) -> SettingsModel:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT value_json FROM settings WHERE key = 'thresholds'"
            ).fetchone()
            if not row:
                return SettingsModel()
            return SettingsModel(**json.loads(row["value_json"]))

    def save_settings(self, settings: SettingsModel) -> SettingsModel:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO settings (key, value_json) VALUES ('thresholds', ?)
                ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json
                """,
                (settings.model_dump_json(),),
            )
        return settings

    # --- VAPID Keys & Push Subscriptions ---
    def get_or_create_vapid_keys(self) -> Dict[str, str]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT value_json FROM settings WHERE key = 'vapid_keys'"
            ).fetchone()
            if row:
                return json.loads(row["value_json"])

            import base64
            from cryptography.hazmat.primitives import serialization
            from py_vapid import Vapid

            vapid = Vapid()
            vapid.generate_keys()
            pub_raw = vapid.public_key.public_bytes(
                serialization.Encoding.X962,
                serialization.PublicFormat.UncompressedPoint,
            )
            public_key = base64.urlsafe_b64encode(pub_raw).rstrip(b"=").decode("ascii")
            private_pem = vapid.private_pem().decode("utf-8")
            keys = {"public_key": public_key, "private_pem": private_pem}
            conn.execute(
                "INSERT INTO settings (key, value_json) VALUES ('vapid_keys', ?)",
                (json.dumps(keys),),
            )
            return keys

    def save_push_subscription(self, sub: PushSubscriptionIn) -> PushSubscriptionOut:
        p256dh = (sub.keys.get("p256dh") or "").strip()
        auth = (sub.keys.get("auth") or "").strip()
        if not p256dh or not auth:
            raise ValueError("Push subscription must include keys.p256dh and keys.auth")
        now = utc_now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO push_subscriptions (endpoint, p256dh, auth, user_agent, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(endpoint) DO UPDATE SET
                    p256dh = excluded.p256dh,
                    auth = excluded.auth,
                    user_agent = excluded.user_agent
                """,
                (sub.endpoint, p256dh, auth, sub.user_agent, now),
            )
            row = conn.execute(
                "SELECT * FROM push_subscriptions WHERE endpoint = ?", (sub.endpoint,)
            ).fetchone()
            return PushSubscriptionOut(
                id=row["id"],
                endpoint=row["endpoint"],
                p256dh=row["p256dh"],
                auth=row["auth"],
                user_agent=row["user_agent"],
                created_at=row["created_at"],
            )

    def list_push_subscriptions(self) -> List[PushSubscriptionOut]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM push_subscriptions ORDER BY id DESC"
            ).fetchall()
            return [
                PushSubscriptionOut(
                    id=r["id"],
                    endpoint=r["endpoint"],
                    p256dh=r["p256dh"],
                    auth=r["auth"],
                    user_agent=r["user_agent"],
                    created_at=r["created_at"],
                )
                for r in rows
            ]

    def delete_push_subscription(self, endpoint: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM push_subscriptions WHERE endpoint = ?", (endpoint,)
            )
            return cur.rowcount > 0
