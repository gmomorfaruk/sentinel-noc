# SentinelNOC — Central Panel & Uptime Monitoring Dashboard

A centralized NOC dashboard to connect **Virtualizor**, **cPanel / WHM**, **Websites (HTTP/HTTPS + SSL Expiry)**, **TCP Ports**, **Custom JSON Health APIs**, and **Incoming Webhooks** in one place with **real-time Server-Sent Events (SSE)** and **Web Audio API sound alarms**.

## Features
- **Virtualizor Integration**: Connects to Admin (`:4085`) or Enduser (`:4083`) JSON API to track node CPU/RAM/Disk, stopped non-suspended VPS, and stopped node services.
- **cPanel / WHM Integration**: Connects to WHM API v1 (`:2087`) or cPanel UAPI (`:2083`) to monitor 1m/5m/15m load averages, monitored service statuses (`httpd`, `mysql`, `exim`, `dovecot`, etc.), and partition disk usage.
- **Website + SSL Monitoring**: Monitors HTTP status codes, optional anti-defacement/error keyword presence, response latency, and TLS certificate days remaining.
- **TCP Port & Custom JSON Monitors**: Monitor database/SSH/mail ports and custom `/health` JSON endpoints.
- **Incoming Webhooks**: Universal `POST /api/webhooks/ingest` and per-panel `POST /api/webhooks/{slug}` endpoints so remote servers/cron scripts/other panels can push alerts directly.
- **Severity-Based Sound Alarms**:
  - **Critical Outages**: Urgent dual-tone siren that **loops every 4.5 seconds** until acknowledged or muted, plus a pulsing red top banner and browser desktop notifications.
  - **Warnings**: Distinct two-tone chime.
  - **Recoveries**: Pleasant rising chime when an incident auto-resolves.

## Quick Start

1. Install the dependencies:
   ```powershell
   py -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   ```
2. Run the dashboard server:
   ```powershell
   .\.venv\Scripts\python.exe -m uvicorn app.main:app --host 0.0.0.0 --port 8080
   ```
   Or double-click `run_dashboard.bat`.
3. Open **http://127.0.0.1:8080** in your browser.
4. Click **"Enable Sound"** in the top bar (required once by browsers so alert sirens can play automatically).
5. Click **"+ Add Panel / Site"** to connect your Virtualizor, WHM/cPanel, websites, TCP ports, or webhook endpoints.

## Running Tests

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```
