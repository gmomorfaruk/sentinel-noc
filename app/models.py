from __future__ import annotations

from enum import Enum
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field


class PanelType(str, Enum):
    WEBSITE = "website"
    TCP_PORT = "tcp_port"
    VIRTUALIZOR = "virtualizor"
    CPANEL_WHM = "cpanel_whm"
    PROXMOX = "proxmox"
    CUSTOM_JSON = "custom_json"
    WEBHOOK = "webhook"


class PanelStatus(str, Enum):
    UP = "up"
    WARNING = "warning"
    DOWN = "down"
    UNKNOWN = "unknown"
    PAUSED = "paused"


class AlertSeverity(str, Enum):
    CRITICAL = "critical"
    WARNING = "warning"
    INFO = "info"


class AlertState(str, Enum):
    OPEN = "open"
    ACKNOWLEDGED = "acknowledged"
    RESOLVED = "resolved"


class PanelCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    panel_type: PanelType
    url: str = Field(default="", max_length=500)
    group_name: str = Field(default="Production", max_length=60)
    interval_seconds: int = Field(default=30, ge=5, le=3600)
    timeout_seconds: int = Field(default=10, ge=2, le=60)
    verify_ssl: bool = Field(default=False)
    enabled: bool = Field(default=True)
    # Type-specific configuration (API keys, tokens, ports, thresholds, expected keywords)
    config: Dict[str, Any] = Field(default_factory=dict)


class PanelUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=120)
    panel_type: Optional[PanelType] = None
    url: Optional[str] = Field(default=None, max_length=500)
    group_name: Optional[str] = Field(default=None, max_length=60)
    interval_seconds: Optional[int] = Field(default=None, ge=5, le=3600)
    timeout_seconds: Optional[int] = Field(default=None, ge=2, le=60)
    verify_ssl: Optional[bool] = None
    enabled: Optional[bool] = None
    config: Optional[Dict[str, Any]] = None


class PanelOut(BaseModel):
    id: int
    name: str
    panel_type: PanelType
    url: str
    group_name: str
    interval_seconds: int
    timeout_seconds: int
    verify_ssl: bool
    enabled: bool
    config: Dict[str, Any]
    status: PanelStatus
    last_checked_at: Optional[str] = None
    last_latency_ms: Optional[float] = None
    last_error: Optional[str] = None
    last_metrics: Dict[str, Any] = Field(default_factory=dict)
    ssl_days_remaining: Optional[int] = None
    created_at: str
    updated_at: str


class AlertOut(BaseModel):
    id: int
    panel_id: Optional[int] = None
    panel_name: str
    source_type: str
    dedup_key: str
    severity: AlertSeverity
    state: AlertState
    title: str
    message: str
    details: Dict[str, Any] = Field(default_factory=dict)
    occurrence_count: int
    created_at: str
    updated_at: str
    acknowledged_at: Optional[str] = None
    resolved_at: Optional[str] = None


class WebhookIngest(BaseModel):
    panel_name: Optional[str] = None
    severity: AlertSeverity = AlertSeverity.CRITICAL
    status: str = Field(default="down")  # down, critical, warning, up, resolved, ok
    title: str = Field(..., min_length=1, max_length=200)
    message: str = Field(default="")
    dedup_key: Optional[str] = None
    details: Dict[str, Any] = Field(default_factory=dict)


class SettingsModel(BaseModel):
    disk_warning_pct: int = Field(default=80, ge=10, le=99)
    disk_critical_pct: int = Field(default=92, ge=10, le=100)
    ram_warning_pct: int = Field(default=85, ge=10, le=99)
    ram_critical_pct: int = Field(default=95, ge=10, le=100)
    load_warning: float = Field(default=4.0, ge=0.5, le=500.0)
    load_critical: float = Field(default=10.0, ge=0.5, le=500.0)
    ssl_warning_days: int = Field(default=14, ge=1, le=90)
    ssl_critical_days: int = Field(default=5, ge=0, le=60)
    webhook_secret: str = Field(default="")
    telegram_bot_token: str = Field(default="")
    telegram_chat_id: str = Field(default="")
    ntfy_topic_url: str = Field(default="")
    discord_webhook_url: str = Field(default="")
    custom_webhook_url: str = Field(default="")
    custom_webhook_secret: str = Field(default="")
    notify_on_resolve: bool = Field(default=True)


class PushSubscriptionIn(BaseModel):
    endpoint: str = Field(..., min_length=10, max_length=2000)
    keys: Dict[str, str]
    user_agent: str = Field(default="", max_length=300)


class PushSubscriptionOut(BaseModel):
    id: int
    endpoint: str
    p256dh: str
    auth: str
    user_agent: str
    created_at: str


class CheckHistoryPoint(BaseModel):
    id: int
    panel_id: int
    status: PanelStatus
    latency_ms: Optional[float]
    error: Optional[str]
    metrics: Dict[str, Any]
    checked_at: str
