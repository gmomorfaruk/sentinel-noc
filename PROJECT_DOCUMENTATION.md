# SentinelNOC — Complete Project Documentation

## 1. Overview
**SentinelNOC** is a centralized, self-hosted **Network Operations Center (NOC) & Uptime Monitoring Dashboard** built with **Python (FastAPI + SQLite)** and a **Progressive Web App (PWA)** frontend. It connects multiple hosting panels, virtualization nodes, websites, TCP services, and incoming webhooks into one real-time screen with severity-based sound alarms and mobile push notifications.

---

## 2. System Architecture & File Map

| File | Responsibility |
| :--- | :--- |
| [app/main.py](app/main.py) | FastAPI application, REST API endpoints, SSE `/api/events` stream, PWA root routes (`/sw.js`, `/manifest.webmanifest`), and static file serving. |
| [app/models.py](app/models.py) | Pydantic data models for panels, alerts, thresholds, webhooks, push subscriptions, and check history. |
| [app/storage.py](app/storage.py) | SQLite persistence (`data/monitor.db` in WAL mode), secret masking (`api_key`, `api_pass`, `api_token`, `password`, `auth_header`), alert deduplication (`open` → `acknowledged` → `resolved`), VAPID keypair generation/storage, and push subscription CRUD. |
| [app/connectors.py](app/connectors.py) | Async health/telemetry connectors for Virtualizor, cPanel/WHM, Proxmox VE, Websites (+ SSL + Error Keywords), TCP Ports, and Custom JSON APIs. |
| [app/monitor.py](app/monitor.py) | Background async scheduler (`MonitorEngine`) that runs due checks concurrently, manages alert state transitions, ingests webhooks, and broadcasts real-time SSE events. |
| [app/notifier.py](app/notifier.py) | Async notification dispatcher (`NotificationDispatcher`) for **Web Push (VAPID)**, **Telegram Bot**, **`ntfy.sh`**, **Discord**, and **Outgoing Custom Webhook** (e.g. PBX SIP bridge). |
| [static/index.html](static/index.html) | NOC dashboard UI, modals (Add/Edit Panel, Panel Details & History, Settings & Mobile Alerts), and PWA meta tags. |
| [static/styles.css](static/styles.css) | Dark-mode NOC styling, pulsing status LEDs, critical outage banner, and mobile-responsive layout. |
| [static/app.js](static/app.js) | Real-time SSE client, **Web Audio API** sound synthesizer (looping critical siren, warning chime, recovery chime), dynamic panel forms, and PWA/Push registration. |
| [static/sw.js](static/sw.js) | Service Worker for offline shell caching, background `push` notification display, and `notificationclick` handling. |
| [static/manifest.webmanifest](static/manifest.webmanifest) | PWA manifest enabling "Install App" / "Add to Home Screen" on Android, iOS, and Desktop. |
| [tests/test_dashboard.py](tests/test_dashboard.py) | Automated `pytest` suite covering storage, connectors, webhooks, alerts, and PWA/VAPID endpoints. |
| [run_dashboard.bat](run_dashboard.bat) | One-click Windows launcher binding `uvicorn` on `0.0.0.0:8080`. |

---

## 3. How It Works

### A. Background Monitoring Loop
1. On startup, `MonitorEngine.start()` launches an async loop that wakes every 2 seconds and checks which enabled panels are due based on their `interval_seconds`.
2. Due panels are checked concurrently (bounded by `asyncio.Semaphore(12)`).
3. Each connector returns a `CheckOutcome` containing `status` (`up`, `warning`, `down`), `latency_ms`, `error`, `metrics` (JSON telemetry), `ssl_days_remaining`, and a list of `DetectedIssue`s.
4. Results are saved to SQLite (`panels` + `check_history`, keeping the latest 200 points per panel).

### B. Alert Lifecycle & Deduplication
- Every issue has a unique `dedup_key` (e.g., `panel:3:services_down` or `panel:1:http_down`).
- **New or Escalated Issue:** Creates an `open` alert, broadcasts `alert_triggered` over SSE, and dispatches mobile/external notifications.
- **Repeated Failure:** Increments `occurrence_count` on the existing `open` or `acknowledged` alert without spamming duplicate notifications.
- **Acknowledge:** Clicking **Acknowledge** (or **Acknowledge & Silence**) sets `state = 'acknowledged'`, which immediately stops the looping critical siren while keeping the incident visible.
- **Auto-Recovery:** When a subsequent check no longer reports that issue, `resolve_alerts_by_prefix()` marks the alert `resolved`, broadcasts `alert_resolved`, plays the recovery chime, and (if enabled) sends a recovery notification.

### C. Real-Time UI & Web Audio Sound Engine
- The browser opens an EventSource connection to `/api/events`.
- **Web Audio API (`static/app.js`):** Synthesizes alarm tones directly in the browser (no external MP3 files required):
  - **Critical Outage:** Urgent dual-tone siren (`880Hz` / `660Hz` / `987Hz`) that **loops every 4.5 seconds** while any `critical` alert remains `open` and unmuted.
  - **Warning:** Two-tone chime (`587Hz` → `440Hz`).
  - **Resolved:** Rising triad chime (`440Hz` → `554Hz` → `659Hz`).

### D. Mobile App (PWA) & Background Notifications
- **PWA Install:** Over HTTPS (or `localhost`), browsers can install SentinelNOC as a standalone app using `manifest.webmanifest` and `sw.js`.
- **VAPID Web Push:** The backend auto-generates and persists a P-256 VAPID keypair in SQLite. Subscribed devices receive background OS push notifications via `pywebpush` even when the app/browser is closed.
- **External Mobile Channels:**
  - **Telegram Bot:** Sends formatted alerts to a Telegram chat/group.
  - **`ntfy.sh`:** Sends push notifications with `Priority: urgent` for critical outages.
  - **Discord:** Sends color-coded embeds to a Discord webhook.
  - **Outgoing Custom Webhook:** `POST`s structured alert JSON (with optional `X-Sentinel-Secret` header) to any external system—such as a **PBX server** to forward alerts as SIP `MESSAGE`s to SIP users.

---

## 4. Supported Panel & Monitor Types

1. **Virtualizor (`virtualizor`)**
   - Supports **Admin API (`:4085`)** and **Enduser API (`:4083`)**.
   - Reads `listvs` (running/stopped/suspended VPS counts and per-VPS summary), `serverinfo` (CPU, RAM %, Disk % in Admin mode), and `services` (stopped node daemons).
   - If API credentials are omitted, falls back to HTTP reachability monitoring.
2. **cPanel / WHM (`cpanel_whm`)**
   - Supports **WHM API v1 (`:2087`)** (`systemloadavg`, `servicestatus`, `get_disk_usage`) and **cPanel UAPI (`:2083`)** (`ResourceUsage/get_usages`).
   - Raises **Critical** alerts if monitored services (`httpd`, `mysql`, `exim`, `dovecot`, `named`, etc.) stop or disk/load thresholds are breached.
3. **Proxmox VE (`proxmox`)**
   - Queries `/api2/json/cluster/resources` using `PVEAPIToken=<token_id>=<secret>`.
   - Tracks online/offline nodes, QEMU VMs & LXC containers, and CPU/RAM/Storage %.
4. **Website (`website`)**
   - Checks HTTP status codes, response latency, **Required Page Keyword** (must exist), **Error / Forbidden Keywords** (comma-separated error strings like `Fatal error, Error establishing a database connection` that trigger `DOWN` even on HTTP `200`), and **TLS/SSL certificate days remaining**.
5. **TCP Port (`tcp_port`)**
   - Direct async TCP socket check (`host` + `port`) for SSH (`22`), RDP (`3389`), MySQL (`3306`), SMTP (`25`), etc.
6. **Custom JSON (`custom_json`)**
   - Polls any `/health` or `/status` JSON endpoint and reads status + nested `alerts` arrays.
7. **Incoming Webhook (`webhook`)**
   - Exposes `POST /api/webhooks/{slug}` (and `POST /api/webhooks/ingest`) so remote servers, cron jobs, or other tools can push `down`/`warning`/`up` events.

---

## 5. Embedding in Another Website (e.g., PBX Project Tab) & SIP Alerts

### Option A: Embed as a Tab
1. Host SentinelNOC on a subdomain over HTTPS (e.g., `https://noc.yourdomain.com`) via Nginx/Caddy reverse proxy.
2. In your PBX website's navigation, add a tab that renders:
   ```html
   <iframe src="https://noc.yourdomain.com" allow="autoplay" style="width:100%;height:85vh;border:0;"></iframe>
   ```
3. *(Alternative)* Build a native tab in your PBX frontend that calls SentinelNOC's REST/SSE APIs (`GET /api/overview`, `GET /api/events`, `POST /api/alerts/{id}/acknowledge`).

### Option B: Forward Alerts to PBX SIP Users
1. Configure **Outgoing Alert Webhook URL** in SentinelNOC to point to your PBX backend endpoint (e.g. `https://pbx.yourdomain.com/api/noc-alert`).
2. When an outage occurs, SentinelNOC sends a `POST` JSON payload containing `event`, `severity`, `panel_name`, `title`, `message`, and `updated_at`.
3. Your PBX backend verifies `X-Sentinel-Secret` and dispatches a SIP `MESSAGE` (e.g. via Asterisk AMI `MessageSend` or ARI) to your on-duty SIP extensions.

---

## 6. Running & Testing

- **Start the Dashboard:**
  ```powershell
  .\.venv\Scripts\python.exe -m uvicorn app.main:app --host 0.0.0.0 --port 8080
  ```
  Or double-click [run_dashboard.bat](run_dashboard.bat) and open `http://127.0.0.1:8080`.
- **Run Automated Tests:**
  ```powershell
  .\.venv\Scripts\python.exe -m pytest -v
  ```
