from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.connectors import (
    check_cpanel_whm,
    check_custom_json,
    check_proxmox,
    check_virtualizor,
    check_website,
)
from app.main import create_app
from app.models import AlertSeverity, AlertState, PanelCreate, PanelStatus, PanelType, PanelUpdate, SettingsModel
from app.storage import Database, MASK_SENTINEL


def test_storage_crud_and_secret_masking(tmp_path):
    db = Database(tmp_path / "test.db")
    created = db.create_panel(
        PanelCreate(
            name="Node-1 Virtualizor",
            panel_type=PanelType.VIRTUALIZOR,
            url="https://node1.example.com:4085",
            config={"api_key": "secret-key", "api_pass": "secret-pass", "api_mode": "admin"},
        )
    )
    assert created.config["api_key"] == MASK_SENTINEL
    assert created.config["api_pass"] == MASK_SENTINEL

    raw = db.get_panel(created.id, mask_secrets=False)
    assert raw is not None
    assert raw.config["api_key"] == "secret-key"

    # Updating with MASK_SENTINEL preserves existing secret
    updated = db.update_panel(
        created.id,
        PanelUpdate(
            name="Node-1 Updated",
            config={"api_key": MASK_SENTINEL, "api_pass": "new-pass", "api_mode": "admin"},
        ),
    )
    assert updated is not None
    assert updated.name == "Node-1 Updated"
    raw_after = db.get_panel(created.id, mask_secrets=False)
    assert raw_after.config["api_key"] == "secret-key"
    assert raw_after.config["api_pass"] == "new-pass"


@pytest.mark.anyio
async def test_website_connector_up_and_down(tmp_path):
    db = Database(tmp_path / "web.db")
    settings = SettingsModel()
    panel = db.create_panel(
        PanelCreate(
            name="Client Store",
            panel_type=PanelType.WEBSITE,
            url="http://shop.example.com",
            config={"expected_keyword": "Add to Cart", "check_ssl": False},
        )
    )
    raw_panel = db.get_panel(panel.id, mask_secrets=False)

    # Healthy response
    transport_ok = httpx.MockTransport(
        lambda req: httpx.Response(200, text="<html><body>Add to Cart</body></html>")
    )
    async with httpx.AsyncClient(transport=transport_ok) as client:
        res_ok = await check_website(raw_panel, settings, client=client)
    assert res_ok.status == PanelStatus.UP
    assert res_ok.issues == []

    # Keyword missing (e.g. DB error page returning 200)
    transport_err = httpx.MockTransport(
        lambda req: httpx.Response(200, text="Error establishing a database connection")
    )
    async with httpx.AsyncClient(transport=transport_err) as client:
        res_bad = await check_website(raw_panel, settings, client=client)
    assert res_bad.status == PanelStatus.DOWN
    assert len(res_bad.issues) == 1
    assert res_bad.issues[0].severity == AlertSeverity.CRITICAL

    # HTTP 503 down
    transport_503 = httpx.MockTransport(lambda req: httpx.Response(503, text="Service Unavailable"))
    async with httpx.AsyncClient(transport=transport_503) as client:
        res_503 = await check_website(raw_panel, settings, client=client)
    assert res_503.status == PanelStatus.DOWN
    assert res_503.issues[0].dedup_suffix == "http_down"


@pytest.mark.anyio
async def test_virtualizor_connector_reads_vps_disk_and_services(tmp_path):
    db = Database(tmp_path / "virt.db")
    settings = SettingsModel(disk_warning_pct=80, disk_critical_pct=92)
    panel = db.create_panel(
        PanelCreate(
            name="KVM-Node-01",
            panel_type=PanelType.VIRTUALIZOR,
            url="https://kvm01.example.com:4085",
            config={"api_key": "k1", "api_pass": "p1", "api_mode": "admin", "watch_stopped_vps": True},
        )
    )
    raw = db.get_panel(panel.id, mask_secrets=False)

    def handler(request: httpx.Request) -> httpx.Response:
        act = request.url.params.get("act")
        if act == "listvs":
            return httpx.Response(
                200,
                json={
                    "vs": {
                        "101": {"vpsid": 101, "hostname": "vps1.example.com", "status": 1, "suspended": 0},
                        "102": {"vpsid": 102, "hostname": "vps2.example.com", "status": 0, "suspended": 0},
                    }
                },
            )
        if act == "serverinfo":
            return httpx.Response(
                200,
                json={"info": {"ram": 64000, "used_ram": 32000, "disk": 1000, "used_disk": 950, "cpu": 45}},
            )
        if act == "services":
            return httpx.Response(200, json={"services": {"libvirtd": {"status": 0}, "nginx": {"status": 1}}})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        outcome = await check_virtualizor(raw, settings, client=client)

    assert outcome.status == PanelStatus.DOWN
    assert outcome.metrics["total_vps"] == 2
    assert outcome.metrics["running_vps"] == 1
    assert outcome.metrics["stopped_vps_count"] == 1
    assert outcome.metrics["disk_pct"] == 95.0
    assert outcome.metrics["down_services"] == ["libvirtd"]
    suffixes = {i.dedup_suffix for i in outcome.issues}
    assert {"stopped_vps", "disk", "services"} <= suffixes


@pytest.mark.anyio
async def test_cpanel_whm_connector_detects_down_service_and_load(tmp_path):
    db = Database(tmp_path / "whm.db")
    settings = SettingsModel(load_warning=4.0, load_critical=10.0)
    panel = db.create_panel(
        PanelCreate(
            name="Shared-WHM-01",
            panel_type=PanelType.CPANEL_WHM,
            url="https://whm01.example.com:2087",
            config={"api_mode": "whm", "username": "root", "api_token": "tok123"},
        )
    )
    raw = db.get_panel(panel.id, mask_secrets=False)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("Authorization") == "whm root:tok123"
        path = request.url.path
        if "systemloadavg" in path:
            return httpx.Response(200, json={"metadata": {"result": 1}, "data": {"one": "5.5", "five": "3.1", "fifteen": "2.0"}})
        if "servicestatus" in path:
            return httpx.Response(
                200,
                json={
                    "metadata": {"result": 1},
                    "data": {
                        "service": [
                            {"name": "httpd", "monitored": 1, "running": 0},
                            {"name": "mysql", "monitored": 1, "running": 1},
                        ]
                    },
                },
            )
        if "get_disk_usage" in path:
            return httpx.Response(
                200,
                json={"metadata": {"result": 1}, "data": {"partition": [{"mount": "/", "percentage": 62}]}},
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        outcome = await check_cpanel_whm(raw, settings, client=client)

    assert outcome.status == PanelStatus.DOWN
    assert outcome.metrics["services_down"] == ["httpd"]
    assert outcome.metrics["max_disk_pct"] == 62.0
    assert any(i.dedup_suffix == "services_down" and i.severity == AlertSeverity.CRITICAL for i in outcome.issues)
    assert any(i.dedup_suffix == "load" and i.severity == AlertSeverity.WARNING for i in outcome.issues)


@pytest.mark.anyio
async def test_custom_json_connector(tmp_path):
    db = Database(tmp_path / "json.db")
    settings = SettingsModel()
    panel = db.create_panel(
        PanelCreate(
            name="Billing API",
            panel_type=PanelType.CUSTOM_JSON,
            url="https://billing.example.com/health",
        )
    )
    raw = db.get_panel(panel.id, mask_secrets=False)
    transport = httpx.MockTransport(
        lambda req: httpx.Response(
            200,
            json={"status": "degraded", "message": "Queue backlog", "alerts": [{"severity": "warning", "title": "SMTP Delay"}]},
        )
    )
    async with httpx.AsyncClient(transport=transport) as client:
        outcome = await check_custom_json(raw, settings, client=client)
    assert outcome.status == PanelStatus.WARNING
    assert len(outcome.issues) >= 1


def test_api_lifecycle_webhooks_and_alert_ack_resolve(tmp_path):
    app = create_app(db_path=tmp_path / "api.db", enable_monitor=False)
    with TestClient(app) as client:
        # Serve UI HTML
        home = client.get("/")
        assert home.status_code == 200
        assert "SentinelNOC" in home.text

        # Create a webhook panel
        r_create = client.post(
            "/api/panels",
            json={
                "name": "DB Backup Cron",
                "panel_type": "webhook",
                "group_name": "Databases",
                "config": {"slug": "db-backup"},
            },
        )
        assert r_create.status_code == 201
        panel_id = r_create.json()["id"]

        # Trigger critical alert via slug webhook
        r_hook = client.post(
            "/api/webhooks/db-backup",
            json={
                "status": "down",
                "severity": "critical",
                "title": "MySQL Replication Broken",
                "message": "Slave SQL thread stopped",
                "dedup_key": "webhook:db-backup:repl",
            },
        )
        assert r_hook.status_code == 200
        alert_id = r_hook.json()["alert"]["id"]

        # Verify panel flipped to DOWN and alert is OPEN
        overview = client.get("/api/overview").json()
        assert overview["counts"]["down"] == 1
        assert overview["counts"]["critical_open"] == 1

        # Acknowledge alert
        r_ack = client.post(f"/api/alerts/{alert_id}/acknowledge")
        assert r_ack.status_code == 200
        assert r_ack.json()["state"] == AlertState.ACKNOWLEDGED.value

        # Send recovery webhook -> alert auto-resolves & panel becomes UP
        r_rec = client.post(
            "/api/webhooks/db-backup",
            json={
                "status": "up",
                "title": "MySQL Replication Restored",
                "dedup_key": "webhook:db-backup:repl",
            },
        )
        assert r_rec.status_code == 200
        assert r_rec.json()["action"] == "resolved"

        overview2 = client.get("/api/overview").json()
        assert overview2["counts"]["up"] == 1
        assert overview2["counts"]["open_alerts"] == 0

        # Test webhook secret enforcement
        s_res = client.put(
            "/api/settings",
            json={
                "disk_warning_pct": 80,
                "disk_critical_pct": 92,
                "ram_warning_pct": 85,
                "ram_critical_pct": 95,
                "load_warning": 4.0,
                "load_critical": 10.0,
                "ssl_warning_days": 14,
                "ssl_critical_days": 5,
                "webhook_secret": "supersecret",
            },
        )
        assert s_res.status_code == 200
        unauth = client.post("/api/webhooks/ingest", json={"title": "Test", "status": "down"})
        assert unauth.status_code == 401
        auth = client.post(
            "/api/webhooks/ingest",
            headers={"X-Webhook-Secret": "supersecret"},
            json={"title": "Test", "status": "down"},
        )
        assert auth.status_code == 200

        # Clean up panel
        r_del = client.delete(f"/api/panels/{panel_id}")
        assert r_del.status_code == 200


@pytest.mark.anyio
async def test_website_forbidden_error_keyword_detection(tmp_path):
    db = Database(tmp_path / "web_err.db")
    settings = SettingsModel()
    panel = db.create_panel(
        PanelCreate(
            name="WordPress Site",
            panel_type=PanelType.WEBSITE,
            url="http://wp.example.com",
            config={
                "forbidden_keywords": "Fatal error, Error establishing a database connection",
                "check_ssl": False,
            },
        )
    )
    raw = db.get_panel(panel.id, mask_secrets=False)
    transport = httpx.MockTransport(
        lambda req: httpx.Response(
            200, text="<html><body><b>Fatal error</b>: Uncaught PDOException</body></html>"
        )
    )
    async with httpx.AsyncClient(transport=transport) as client:
        res = await check_website(raw, settings, client=client)
    assert res.status == PanelStatus.DOWN
    assert res.metrics["matched_error_keyword"] == "Fatal error"
    assert res.issues[0].dedup_suffix == "error_keyword"


@pytest.mark.anyio
async def test_proxmox_connector_reads_nodes_vms_and_resources(tmp_path):
    db = Database(tmp_path / "pve.db")
    settings = SettingsModel(ram_warning_pct=85, disk_critical_pct=92)
    panel = db.create_panel(
        PanelCreate(
            name="Proxmox-Cluster-1",
            panel_type=PanelType.PROXMOX,
            url="https://pve1.example.com:8006",
            config={
                "token_id": "root@pam!noc",
                "api_token": "secret-uuid",
                "watch_stopped_vms": True,
            },
        )
    )
    raw = db.get_panel(panel.id, mask_secrets=False)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("Authorization") == "PVEAPIToken=root@pam!noc=secret-uuid"
        assert request.url.path == "/api2/json/cluster/resources"
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "type": "node",
                        "node": "pve1",
                        "status": "online",
                        "cpu": 0.25,
                        "mem": 880,
                        "maxmem": 1000,
                        "disk": 500,
                        "maxdisk": 1000,
                    },
                    {"type": "node", "node": "pve2", "status": "offline", "cpu": 0, "mem": 0, "maxmem": 1000},
                    {"type": "qemu", "vmid": 100, "name": "web-vm", "status": "running", "template": 0},
                    {"type": "lxc", "vmid": 101, "name": "mail-ct", "status": "stopped", "template": 0},
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        outcome = await check_proxmox(raw, settings, client=client)

    assert outcome.status == PanelStatus.DOWN
    assert outcome.metrics["nodes_total"] == 2
    assert outcome.metrics["nodes_online"] == 1
    assert outcome.metrics["offline_nodes"] == ["pve2"]
    assert outcome.metrics["vms_total"] == 2
    assert outcome.metrics["vms_running"] == 1
    assert outcome.metrics["stopped_vms"] == ["mail-ct"]
    assert outcome.metrics["ram_pct"] == 88.0
    suffixes = {i.dedup_suffix for i in outcome.issues}
    assert {"offline_nodes", "stopped_vms", "ram"} <= suffixes


def test_pwa_assets_vapid_and_push_subscriptions(tmp_path, monkeypatch):
    app = create_app(db_path=tmp_path / "pwa.db", enable_monitor=False)
    with TestClient(app) as client:
        manifest = client.get("/manifest.webmanifest")
        assert manifest.status_code == 200
        assert manifest.json()["short_name"] == "SentinelNOC"

        sw = client.get("/sw.js")
        assert sw.status_code == 200
        assert "addEventListener(\"push\"" in sw.text

        icon = client.get("/static/icons/icon-192.png")
        assert icon.status_code == 200
        assert icon.content[:4] == b"\x89PNG"

        # VAPID public key is generated and stable across calls
        k1 = client.get("/api/push/public-key").json()["public_key"]
        k2 = client.get("/api/push/public-key").json()["public_key"]
        assert k1 == k2
        assert len(k1) > 40

        # Subscribe & verify count
        sub_res = client.post(
            "/api/push/subscribe",
            json={
                "endpoint": "https://fcm.googleapis.com/fcm/send/test-endpoint-1",
                "keys": {"p256dh": "test_p256dh_key", "auth": "test_auth_key"},
            },
        )
        assert sub_res.status_code == 200
        assert sub_res.json()["subscribers_count"] == 1

        # Mock single webpush dispatch inside notifier test
        called = []
        monkeypatch.setattr(
            app.state.notifier,
            "_send_single_webpush",
            lambda endpoint, p256dh, auth, private_pem, payload_json: called.append(
                (endpoint, json.loads(payload_json))
            ),
        )
        test_res = client.post("/api/notifications/test")
        assert test_res.status_code == 200
        assert test_res.json()["web_push"]["sent"] == 1
        assert len(called) == 1
        assert called[0][1]["severity"] == "critical"

        # Unsubscribe
        del_res = client.delete(
            "/api/push/subscribe",
            params={"endpoint": "https://fcm.googleapis.com/fcm/send/test-endpoint-1"},
        )
        assert del_res.status_code == 200
        assert del_res.json()["unsubscribed"] is True
        assert del_res.json()["subscribers_count"] == 0
