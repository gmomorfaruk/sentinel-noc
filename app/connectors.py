from __future__ import annotations

import asyncio
import json
import socket
import ssl
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import httpx

from app.models import AlertSeverity, PanelOut, PanelStatus, PanelType, SettingsModel


@dataclass
class DetectedIssue:
    dedup_suffix: str
    severity: AlertSeverity
    title: str
    message: str
    details: Dict[str, Any] = field(default_factory=dict)


@dataclass
class CheckOutcome:
    status: PanelStatus
    latency_ms: Optional[float] = None
    error: Optional[str] = None
    metrics: Dict[str, Any] = field(default_factory=dict)
    ssl_days_remaining: Optional[int] = None
    issues: List[DetectedIssue] = field(default_factory=list)


def _fetch_ssl_expiry_days(hostname: str, port: int, timeout: float) -> Optional[int]:
    try:
        verified_ctx = ssl.create_default_context()
        with socket.create_connection((hostname, port), timeout=timeout) as sock:
            with verified_ctx.wrap_socket(sock, server_hostname=hostname) as ssock:
                cert = ssock.getpeercert()
                not_after = cert.get("notAfter") if cert else None
                if not_after:
                    expires = datetime.strptime(not_after, "%b %d %H:%M:%S %Y %Z").replace(
                        tzinfo=timezone.utc
                    )
                    delta = expires - datetime.now(timezone.utc)
                    return int(delta.total_seconds() // 86400)
    except Exception:
        return None
    return None


def _build_client(panel: PanelOut) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=panel.timeout_seconds,
        verify=panel.verify_ssl,
        follow_redirects=True,
        headers={"User-Agent": "SentinelNOC-CentralDashboard/1.0"},
    )


async def check_website(
    panel: PanelOut, settings: SettingsModel, client: Optional[httpx.AsyncClient] = None
) -> CheckOutcome:
    url = panel.url.strip()
    if not url:
        return CheckOutcome(
            status=PanelStatus.DOWN,
            error="No URL configured",
            issues=[
                DetectedIssue(
                    "config",
                    AlertSeverity.CRITICAL,
                    f"{panel.name}: Missing URL",
                    "Website target has no URL configured.",
                )
            ],
        )
    if not url.startswith(("http://", "https://")):
        url = f"https://{url}"

    cfg = panel.config or {}
    expected_status = cfg.get("expected_status")
    expected_keyword = (cfg.get("expected_keyword") or "").strip()
    forbidden_raw = (cfg.get("forbidden_keywords") or "").strip()
    forbidden_keywords = [k.strip() for k in forbidden_raw.split(",") if k.strip()]
    check_ssl = cfg.get("check_ssl", True)

    owns_client = client is None
    if owns_client:
        client = _build_client(panel)

    issues: List[DetectedIssue] = []
    start = time.perf_counter()
    try:
        resp = await client.get(url)
        latency_ms = round((time.perf_counter() - start) * 1000, 1)
        code = resp.status_code

        status_ok = (
            (code == int(expected_status))
            if expected_status
            else (200 <= code < 400)
        )
        keyword_ok = True
        if expected_keyword and expected_keyword not in resp.text:
            keyword_ok = False

        matched_error_kw: Optional[str] = None
        if forbidden_keywords:
            lower_body = resp.text.lower()
            for kw in forbidden_keywords:
                if kw.lower() in lower_body:
                    matched_error_kw = kw
                    break

        ssl_days: Optional[int] = None
        parsed = urlparse(url)
        if check_ssl and parsed.scheme == "https" and parsed.hostname:
            port = parsed.port or 443
            try:
                ssl_days = await asyncio.to_thread(
                    _fetch_ssl_expiry_days, parsed.hostname, port, min(panel.timeout_seconds, 5)
                )
            except Exception:
                ssl_days = None

        metrics = {
            "http_status": code,
            "final_url": str(resp.url),
            "content_length": len(resp.content or b""),
            "keyword_matched": keyword_ok if expected_keyword else None,
            "matched_error_keyword": matched_error_kw,
            "ssl_days_remaining": ssl_days,
        }

        if not status_ok:
            msg = f"HTTP {code} returned by {url}"
            issues.append(
                DetectedIssue(
                    "http_down",
                    AlertSeverity.CRITICAL,
                    f"{panel.name} is DOWN (HTTP {code})",
                    msg,
                    {"http_status": code, "url": url},
                )
            )
            return CheckOutcome(
                status=PanelStatus.DOWN,
                latency_ms=latency_ms,
                error=msg,
                metrics=metrics,
                ssl_days_remaining=ssl_days,
                issues=issues,
            )

        if matched_error_kw:
            msg = f"Error text '{matched_error_kw}' detected on {url}"
            issues.append(
                DetectedIssue(
                    "error_keyword",
                    AlertSeverity.CRITICAL,
                    f"{panel.name}: Page Error Detected",
                    msg,
                    {"url": url, "matched_error_keyword": matched_error_kw},
                )
            )
            return CheckOutcome(
                status=PanelStatus.DOWN,
                latency_ms=latency_ms,
                error=msg,
                metrics=metrics,
                ssl_days_remaining=ssl_days,
                issues=issues,
            )

        if not keyword_ok:
            msg = f"Expected keyword '{expected_keyword}' missing from {url}"
            issues.append(
                DetectedIssue(
                    "keyword_missing",
                    AlertSeverity.CRITICAL,
                    f"{panel.name}: Content Check Failed",
                    msg,
                    {"url": url, "expected_keyword": expected_keyword},
                )
            )
            return CheckOutcome(
                status=PanelStatus.DOWN,
                latency_ms=latency_ms,
                error=msg,
                metrics=metrics,
                ssl_days_remaining=ssl_days,
                issues=issues,
            )

        overall_status = PanelStatus.UP
        if ssl_days is not None:
            if ssl_days <= settings.ssl_critical_days:
                overall_status = PanelStatus.DOWN
                issues.append(
                    DetectedIssue(
                        "ssl_expiry",
                        AlertSeverity.CRITICAL,
                        f"{panel.name}: SSL Certificate Expiring ({ssl_days}d)",
                        f"TLS certificate for {parsed.hostname} expires in {ssl_days} day(s).",
                        {"ssl_days_remaining": ssl_days},
                    )
                )
            elif ssl_days <= settings.ssl_warning_days:
                overall_status = PanelStatus.WARNING
                issues.append(
                    DetectedIssue(
                        "ssl_expiry",
                        AlertSeverity.WARNING,
                        f"{panel.name}: SSL Expiring Soon ({ssl_days}d)",
                        f"TLS certificate for {parsed.hostname} expires in {ssl_days} day(s).",
                        {"ssl_days_remaining": ssl_days},
                    )
                )

        return CheckOutcome(
            status=overall_status,
            latency_ms=latency_ms,
            metrics=metrics,
            ssl_days_remaining=ssl_days,
            issues=issues,
        )
    except Exception as exc:
        latency_ms = round((time.perf_counter() - start) * 1000, 1)
        err = f"{type(exc).__name__}: {exc}"
        issues.append(
            DetectedIssue(
                "unreachable",
                AlertSeverity.CRITICAL,
                f"{panel.name} is UNREACHABLE",
                f"Failed to reach {url}: {err}",
                {"url": url, "error": err},
            )
        )
        return CheckOutcome(
            status=PanelStatus.DOWN,
            latency_ms=latency_ms,
            error=err,
            issues=issues,
        )
    finally:
        if owns_client:
            await client.aclose()


async def check_tcp_port(panel: PanelOut) -> CheckOutcome:
    cfg = panel.config or {}
    host = (cfg.get("host") or "").strip()
    if not host and panel.url:
        parsed = urlparse(panel.url if "://" in panel.url else f"tcp://{panel.url}")
        host = parsed.hostname or ""
    port = int(cfg.get("port") or (urlparse(panel.url).port if "://" in panel.url else 0) or 80)

    if not host:
        return CheckOutcome(
            status=PanelStatus.DOWN,
            error="No host specified for TCP check",
            issues=[
                DetectedIssue(
                    "config",
                    AlertSeverity.CRITICAL,
                    f"{panel.name}: Missing Host",
                    "TCP port check requires a host.",
                )
            ],
        )

    start = time.perf_counter()
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=panel.timeout_seconds
        )
        latency_ms = round((time.perf_counter() - start) * 1000, 1)
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        return CheckOutcome(
            status=PanelStatus.UP,
            latency_ms=latency_ms,
            metrics={"host": host, "port": port, "reachable": True},
        )
    except Exception as exc:
        latency_ms = round((time.perf_counter() - start) * 1000, 1)
        err = f"TCP {host}:{port} failed ({type(exc).__name__}: {exc})"
        return CheckOutcome(
            status=PanelStatus.DOWN,
            latency_ms=latency_ms,
            error=err,
            metrics={"host": host, "port": port, "reachable": False},
            issues=[
                DetectedIssue(
                    "tcp_down",
                    AlertSeverity.CRITICAL,
                    f"{panel.name}: Port {port} Down",
                    err,
                    {"host": host, "port": port},
                )
            ],
        )


def _to_float(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        return float(str(val).replace("%", "").strip())
    except (ValueError, TypeError):
        return None


async def check_virtualizor(
    panel: PanelOut, settings: SettingsModel, client: Optional[httpx.AsyncClient] = None
) -> CheckOutcome:
    cfg = panel.config or {}
    base_url = (panel.url or "").strip().rstrip("/")
    api_key = (cfg.get("api_key") or "").strip()
    api_pass = (cfg.get("api_pass") or "").strip()
    api_mode = (cfg.get("api_mode") or "admin").lower()
    watch_stopped_vps = bool(cfg.get("watch_stopped_vps", False))

    if not base_url:
        return CheckOutcome(
            status=PanelStatus.DOWN,
            error="Virtualizor URL not configured",
            issues=[
                DetectedIssue(
                    "config",
                    AlertSeverity.CRITICAL,
                    f"{panel.name}: Missing Virtualizor URL",
                    "Set the Virtualizor panel URL (e.g. https://node.example.com:4085).",
                )
            ],
        )

    owns_client = client is None
    if owns_client:
        client = _build_client(panel)

    start = time.perf_counter()
    issues: List[DetectedIssue] = []
    metrics: Dict[str, Any] = {"api_mode": api_mode}

    try:
        if not api_key or not api_pass:
            # Fallback to reachability check if credentials haven't been entered yet
            resp = await client.get(base_url)
            latency_ms = round((time.perf_counter() - start) * 1000, 1)
            if resp.status_code >= 500:
                msg = f"Virtualizor web panel returned HTTP {resp.status_code}"
                issues.append(
                    DetectedIssue(
                        "panel_http",
                        AlertSeverity.CRITICAL,
                        f"{panel.name}: Virtualizor Error (HTTP {resp.status_code})",
                        msg,
                    )
                )
                return CheckOutcome(
                    status=PanelStatus.DOWN,
                    latency_ms=latency_ms,
                    error=msg,
                    metrics={"http_status": resp.status_code, "auth_configured": False},
                    issues=issues,
                )
            issues.append(
                DetectedIssue(
                    "missing_creds",
                    AlertSeverity.INFO,
                    f"{panel.name}: Reachable (API credentials not set)",
                    "Panel HTTP responded, but API key/pass is needed to read VPS, node RAM/disk, and services.",
                )
            )
            return CheckOutcome(
                status=PanelStatus.WARNING,
                latency_ms=latency_ms,
                metrics={"http_status": resp.status_code, "auth_configured": False},
                issues=issues,
            )

        auth_params = {"api": "json", "apikey": api_key, "apipass": api_pass}
        endpoint = f"{base_url}/index.php" if not base_url.endswith(".php") else base_url

        # 1) Query VPS list
        list_resp = await client.get(endpoint, params={**auth_params, "act": "listvs"})
        latency_ms = round((time.perf_counter() - start) * 1000, 1)
        list_resp.raise_for_status()
        list_data = list_resp.json()

        if isinstance(list_data, dict) and list_data.get("error"):
            err_msg = str(list_data["error"])
            issues.append(
                DetectedIssue(
                    "api_error",
                    AlertSeverity.CRITICAL,
                    f"{panel.name}: Virtualizor API Error",
                    err_msg,
                )
            )
            return CheckOutcome(
                status=PanelStatus.DOWN,
                latency_ms=latency_ms,
                error=err_msg,
                metrics=metrics,
                issues=issues,
            )

        vs_map = list_data.get("vs") or {}
        if isinstance(vs_map, list):
            vs_items = vs_map
        elif isinstance(vs_map, dict):
            vs_items = list(vs_map.values())
        else:
            vs_items = []

        running_vps = 0
        stopped_vps: List[str] = []
        suspended_vps = 0
        vps_summary: List[Dict[str, Any]] = []
        for vm in vs_items:
            if not isinstance(vm, dict):
                continue
            vm_name = str(vm.get("hostname") or vm.get("vps_name") or vm.get("vpsid") or "vm")
            is_suspended = str(vm.get("suspended", "0")) == "1"
            vm_status = str(vm.get("status", "1")).lower()
            is_running = not is_suspended and vm_status in ("1", "running", "online", "up", "true")
            if is_suspended:
                suspended_vps += 1
            elif is_running:
                running_vps += 1
            else:
                stopped_vps.append(vm_name)
            vps_summary.append(
                {
                    "vpsid": vm.get("vpsid"),
                    "name": vm_name,
                    "status": "suspended" if is_suspended else ("running" if is_running else "stopped"),
                    "ram_mb": vm.get("ram"),
                    "space_gb": vm.get("space"),
                    "cores": vm.get("cores"),
                }
            )

        metrics.update(
            {
                "total_vps": len(vs_items),
                "running_vps": running_vps,
                "stopped_vps_count": len(stopped_vps),
                "stopped_vps": stopped_vps[:15],
                "suspended_vps": suspended_vps,
                "vps_list": vps_summary[:30],
            }
        )

        if watch_stopped_vps and stopped_vps:
            issues.append(
                DetectedIssue(
                    "stopped_vps",
                    AlertSeverity.CRITICAL,
                    f"{panel.name}: {len(stopped_vps)} VPS Offline",
                    f"Stopped non-suspended VPS: {', '.join(stopped_vps[:10])}",
                    {"stopped_vps": stopped_vps},
                )
            )

        # 2) In admin mode, fetch serverinfo & services if supported
        if api_mode == "admin":
            try:
                srv_resp = await client.get(
                    endpoint, params={**auth_params, "act": "serverinfo"}
                )
                if srv_resp.status_code == 200:
                    srv_data = srv_resp.json()
                    info = srv_data.get("info") or srv_data.get("serverinfo") or srv_data
                    if isinstance(info, dict):
                        ram_total = _to_float(info.get("ram") or info.get("total_ram"))
                        ram_used = _to_float(info.get("used_ram") or info.get("ram_used"))
                        ram_pct = _to_float(info.get("ram_percent"))
                        if ram_pct is None and ram_total and ram_used is not None and ram_total > 0:
                            ram_pct = round((ram_used / ram_total) * 100, 1)

                        disk_total = _to_float(info.get("disk") or info.get("total_disk"))
                        disk_used = _to_float(info.get("used_disk") or info.get("disk_used"))
                        disk_pct = _to_float(info.get("disk_percent"))
                        if disk_pct is None and disk_total and disk_used is not None and disk_total > 0:
                            disk_pct = round((disk_used / disk_total) * 100, 1)

                        cpu_pct = _to_float(info.get("cpu") or info.get("cpu_percent"))
                        load_avg = _to_float(info.get("load") or info.get("load_avg"))
                        metrics.update(
                            {
                                "ram_pct": ram_pct,
                                "disk_pct": disk_pct,
                                "cpu_pct": cpu_pct,
                                "load_avg": load_avg,
                            }
                        )
                        if disk_pct is not None:
                            if disk_pct >= settings.disk_critical_pct:
                                issues.append(
                                    DetectedIssue(
                                        "disk",
                                        AlertSeverity.CRITICAL,
                                        f"{panel.name}: Disk Critical ({disk_pct}%)",
                                        f"Virtualizor node disk usage at {disk_pct}%.",
                                        {"disk_pct": disk_pct},
                                    )
                                )
                            elif disk_pct >= settings.disk_warning_pct:
                                issues.append(
                                    DetectedIssue(
                                        "disk",
                                        AlertSeverity.WARNING,
                                        f"{panel.name}: Disk High ({disk_pct}%)",
                                        f"Virtualizor node disk usage at {disk_pct}%.",
                                        {"disk_pct": disk_pct},
                                    )
                                )
                        if ram_pct is not None:
                            if ram_pct >= settings.ram_critical_pct:
                                issues.append(
                                    DetectedIssue(
                                        "ram",
                                        AlertSeverity.CRITICAL,
                                        f"{panel.name}: RAM Critical ({ram_pct}%)",
                                        f"Virtualizor node RAM usage at {ram_pct}%.",
                                        {"ram_pct": ram_pct},
                                    )
                                )
                            elif ram_pct >= settings.ram_warning_pct:
                                issues.append(
                                    DetectedIssue(
                                        "ram",
                                        AlertSeverity.WARNING,
                                        f"{panel.name}: RAM High ({ram_pct}%)",
                                        f"Virtualizor node RAM usage at {ram_pct}%.",
                                        {"ram_pct": ram_pct},
                                    )
                                )
            except Exception:
                pass

            try:
                svc_resp = await client.get(
                    endpoint, params={**auth_params, "act": "services"}
                )
                if svc_resp.status_code == 200:
                    svc_data = svc_resp.json()
                    services = svc_data.get("services") or {}
                    down_services: List[str] = []
                    if isinstance(services, dict):
                        for s_name, s_val in services.items():
                            state_str = (
                                str(s_val.get("status", "1"))
                                if isinstance(s_val, dict)
                                else str(s_val)
                            ).lower()
                            if state_str in ("0", "down", "stopped", "false", "offline"):
                                down_services.append(s_name)
                    if down_services:
                        metrics["down_services"] = down_services
                        issues.append(
                            DetectedIssue(
                                "services",
                                AlertSeverity.CRITICAL,
                                f"{panel.name}: Node Service(s) Down",
                                f"Stopped Virtualizor services: {', '.join(down_services)}",
                                {"down_services": down_services},
                            )
                        )
            except Exception:
                pass

        has_crit = any(i.severity == AlertSeverity.CRITICAL for i in issues)
        has_warn = any(i.severity == AlertSeverity.WARNING for i in issues)
        status = (
            PanelStatus.DOWN if has_crit else (PanelStatus.WARNING if has_warn else PanelStatus.UP)
        )
        return CheckOutcome(
            status=status,
            latency_ms=latency_ms,
            metrics=metrics,
            issues=issues,
        )
    except Exception as exc:
        latency_ms = round((time.perf_counter() - start) * 1000, 1)
        err = f"{type(exc).__name__}: {exc}"
        issues.append(
            DetectedIssue(
                "unreachable",
                AlertSeverity.CRITICAL,
                f"{panel.name}: Virtualizor Node Unreachable",
                f"Failed to query {base_url}: {err}",
            )
        )
        return CheckOutcome(
            status=PanelStatus.DOWN,
            latency_ms=latency_ms,
            error=err,
            metrics=metrics,
            issues=issues,
        )
    finally:
        if owns_client:
            await client.aclose()


async def check_cpanel_whm(
    panel: PanelOut, settings: SettingsModel, client: Optional[httpx.AsyncClient] = None
) -> CheckOutcome:
    cfg = panel.config or {}
    base_url = (panel.url or "").strip().rstrip("/")
    username = (cfg.get("username") or "root").strip()
    api_token = (cfg.get("api_token") or "").strip()
    api_mode = (cfg.get("api_mode") or "whm").lower()  # whm (2087) or cpanel (2083)

    if not base_url:
        return CheckOutcome(
            status=PanelStatus.DOWN,
            error="cPanel/WHM URL not configured",
            issues=[
                DetectedIssue(
                    "config",
                    AlertSeverity.CRITICAL,
                    f"{panel.name}: Missing URL",
                    "Set the WHM/cPanel URL (e.g. https://server.example.com:2087).",
                )
            ],
        )

    owns_client = client is None
    if owns_client:
        client = _build_client(panel)

    start = time.perf_counter()
    issues: List[DetectedIssue] = []
    metrics: Dict[str, Any] = {"api_mode": api_mode}

    try:
        if not api_token:
            resp = await client.get(base_url)
            latency_ms = round((time.perf_counter() - start) * 1000, 1)
            if resp.status_code >= 500:
                msg = f"Panel returned HTTP {resp.status_code}"
                issues.append(
                    DetectedIssue(
                        "panel_http",
                        AlertSeverity.CRITICAL,
                        f"{panel.name}: Panel Error (HTTP {resp.status_code})",
                        msg,
                    )
                )
                return CheckOutcome(
                    status=PanelStatus.DOWN,
                    latency_ms=latency_ms,
                    error=msg,
                    metrics={"http_status": resp.status_code, "auth_configured": False},
                    issues=issues,
                )
            issues.append(
                DetectedIssue(
                    "missing_creds",
                    AlertSeverity.INFO,
                    f"{panel.name}: Reachable (API Token not set)",
                    "Panel responded, but a WHM/cPanel API Token is required to inspect services, load, and disk.",
                )
            )
            return CheckOutcome(
                status=PanelStatus.WARNING,
                latency_ms=latency_ms,
                metrics={"http_status": resp.status_code, "auth_configured": False},
                issues=issues,
            )

        if api_mode == "cpanel":
            headers = {"Authorization": f"cpanel {username}:{api_token}"}
            resp = await client.get(
                f"{base_url}/execute/ResourceUsage/get_usages", headers=headers
            )
            latency_ms = round((time.perf_counter() - start) * 1000, 1)
            resp.raise_for_status()
            payload = resp.json()
            if payload.get("status") == 0:
                errs = "; ".join(payload.get("errors") or ["cPanel UAPI returned status 0"])
                issues.append(
                    DetectedIssue(
                        "api_error",
                        AlertSeverity.CRITICAL,
                        f"{panel.name}: cPanel API Error",
                        errs,
                    )
                )
                return CheckOutcome(
                    status=PanelStatus.DOWN,
                    latency_ms=latency_ms,
                    error=errs,
                    metrics=metrics,
                    issues=issues,
                )
            usages = payload.get("data") or []
            parsed_usages: Dict[str, Any] = {}
            for item in usages:
                if not isinstance(item, dict):
                    continue
                uid = item.get("id") or item.get("description") or "metric"
                usage = _to_float(item.get("usage"))
                maximum = _to_float(item.get("maximum"))
                pct = round((usage / maximum) * 100, 1) if (usage is not None and maximum and maximum > 0) else None
                parsed_usages[uid] = {"usage": usage, "maximum": maximum, "pct": pct}
                if pct is not None and pct >= settings.disk_critical_pct and "disk" in str(uid).lower():
                    issues.append(
                        DetectedIssue(
                            f"usage:{uid}",
                            AlertSeverity.CRITICAL,
                            f"{panel.name}: {uid} Critical ({pct}%)",
                            f"cPanel resource {uid} is at {pct}%.",
                        )
                    )
                elif pct is not None and pct >= settings.disk_warning_pct and "disk" in str(uid).lower():
                    issues.append(
                        DetectedIssue(
                            f"usage:{uid}",
                            AlertSeverity.WARNING,
                            f"{panel.name}: {uid} High ({pct}%)",
                            f"cPanel resource {uid} is at {pct}%.",
                        )
                    )
            metrics["usages"] = parsed_usages
        else:
            # WHM API v1
            headers = {"Authorization": f"whm {username}:{api_token}"}
            load_resp, svc_resp, disk_resp = await asyncio.gather(
                client.get(f"{base_url}/json-api/systemloadavg?api.version=1", headers=headers),
                client.get(f"{base_url}/json-api/servicestatus?api.version=1", headers=headers),
                client.get(f"{base_url}/json-api/get_disk_usage?api.version=1", headers=headers),
                return_exceptions=True,
            )
            latency_ms = round((time.perf_counter() - start) * 1000, 1)

            # Handle total auth/connection failure
            if isinstance(svc_resp, Exception) and isinstance(load_resp, Exception):
                raise svc_resp

            # Parse load average
            if not isinstance(load_resp, Exception) and load_resp.status_code == 200:
                ldata = load_resp.json()
                meta = ldata.get("metadata") or {}
                if meta.get("result") == 0:
                    raise RuntimeError(meta.get("reason") or "WHM authentication failed")
                d = ldata.get("data") or {}
                one = _to_float(d.get("one"))
                five = _to_float(d.get("five"))
                fifteen = _to_float(d.get("fifteen"))
                metrics["load"] = {"1m": one, "5m": five, "15m": fifteen}
                if one is not None:
                    if one >= settings.load_critical:
                        issues.append(
                            DetectedIssue(
                                "load",
                                AlertSeverity.CRITICAL,
                                f"{panel.name}: Critical Server Load ({one})",
                                f"1m load average is {one} (threshold {settings.load_critical}).",
                                {"load": metrics["load"]},
                            )
                        )
                    elif one >= settings.load_warning:
                        issues.append(
                            DetectedIssue(
                                "load",
                                AlertSeverity.WARNING,
                                f"{panel.name}: High Server Load ({one})",
                                f"1m load average is {one} (threshold {settings.load_warning}).",
                                {"load": metrics["load"]},
                            )
                        )

            # Parse services
            if not isinstance(svc_resp, Exception) and svc_resp.status_code == 200:
                sdata = svc_resp.json()
                meta = sdata.get("metadata") or {}
                if meta.get("result") == 0:
                    raise RuntimeError(meta.get("reason") or "WHM servicestatus failed")
                services = (sdata.get("data") or {}).get("service") or []
                down_svcs: List[str] = []
                up_svcs: List[str] = []
                for svc in services:
                    if not isinstance(svc, dict):
                        continue
                    sname = str(svc.get("name") or "service")
                    monitored = int(svc.get("monitored", 1) or 0)
                    running = int(svc.get("running", 1) or 0)
                    if monitored and running == 0:
                        down_svcs.append(sname)
                    elif running == 1:
                        up_svcs.append(sname)
                metrics["services_up_count"] = len(up_svcs)
                metrics["services_down"] = down_svcs
                if down_svcs:
                    issues.append(
                        DetectedIssue(
                            "services_down",
                            AlertSeverity.CRITICAL,
                            f"{panel.name}: WHM Service(s) Down ({', '.join(down_svcs)})",
                            f"Monitored WHM services not running: {', '.join(down_svcs)}",
                            {"services_down": down_svcs},
                        )
                    )

            # Parse disk partitions
            if not isinstance(disk_resp, Exception) and disk_resp.status_code == 200:
                ddata = disk_resp.json()
                partitions = (ddata.get("data") or {}).get("partition") or []
                max_pct = 0.0
                worst_mount = "/"
                part_list: List[Dict[str, Any]] = []
                for p in partitions:
                    if not isinstance(p, dict):
                        continue
                    pct = _to_float(p.get("percentage"))
                    mount = str(p.get("mount") or "/")
                    part_list.append({"mount": mount, "percentage": pct})
                    if pct is not None and pct > max_pct:
                        max_pct = pct
                        worst_mount = mount
                metrics["partitions"] = part_list
                metrics["max_disk_pct"] = max_pct
                if max_pct >= settings.disk_critical_pct:
                    issues.append(
                        DetectedIssue(
                            "disk",
                            AlertSeverity.CRITICAL,
                            f"{panel.name}: Disk Full on {worst_mount} ({max_pct}%)",
                            f"Partition {worst_mount} usage is {max_pct}%.",
                            {"mount": worst_mount, "percentage": max_pct},
                        )
                    )
                elif max_pct >= settings.disk_warning_pct:
                    issues.append(
                        DetectedIssue(
                            "disk",
                            AlertSeverity.WARNING,
                            f"{panel.name}: Disk High on {worst_mount} ({max_pct}%)",
                            f"Partition {worst_mount} usage is {max_pct}%.",
                            {"mount": worst_mount, "percentage": max_pct},
                        )
                    )

        has_crit = any(i.severity == AlertSeverity.CRITICAL for i in issues)
        has_warn = any(i.severity == AlertSeverity.WARNING for i in issues)
        status = (
            PanelStatus.DOWN if has_crit else (PanelStatus.WARNING if has_warn else PanelStatus.UP)
        )
        return CheckOutcome(
            status=status,
            latency_ms=latency_ms,
            metrics=metrics,
            issues=issues,
        )
    except Exception as exc:
        latency_ms = round((time.perf_counter() - start) * 1000, 1)
        err = f"{type(exc).__name__}: {exc}"
        issues.append(
            DetectedIssue(
                "unreachable",
                AlertSeverity.CRITICAL,
                f"{panel.name}: cPanel/WHM Unreachable",
                f"Failed to query {base_url}: {err}",
            )
        )
        return CheckOutcome(
            status=PanelStatus.DOWN,
            latency_ms=latency_ms,
            error=err,
            metrics=metrics,
            issues=issues,
        )
    finally:
        if owns_client:
            await client.aclose()


async def check_custom_json(
    panel: PanelOut, settings: SettingsModel, client: Optional[httpx.AsyncClient] = None
) -> CheckOutcome:
    url = (panel.url or "").strip()
    cfg = panel.config or {}
    auth_header = (cfg.get("auth_header") or "").strip()
    status_field = (cfg.get("status_field") or "status").strip()

    if not url:
        return CheckOutcome(
            status=PanelStatus.DOWN,
            error="Custom JSON endpoint URL missing",
            issues=[
                DetectedIssue(
                    "config",
                    AlertSeverity.CRITICAL,
                    f"{panel.name}: Missing URL",
                    "Custom JSON monitor needs an endpoint URL.",
                )
            ],
        )

    owns_client = client is None
    if owns_client:
        client = _build_client(panel)

    headers = {"Authorization": auth_header} if auth_header else {}
    start = time.perf_counter()
    issues: List[DetectedIssue] = []

    try:
        resp = await client.get(url, headers=headers)
        latency_ms = round((time.perf_counter() - start) * 1000, 1)
        resp.raise_for_status()
        data = resp.json()

        metrics = data if isinstance(data, dict) else {"value": data}
        raw_status = None
        if isinstance(data, dict):
            raw_status = data.get(status_field)
            if raw_status is None:
                raw_status = data.get("ok") if "ok" in data else data.get("healthy")

        status_str = str(raw_status).strip().lower() if raw_status is not None else "ok"
        if status_str in ("down", "error", "critical", "fail", "failed", "false", "unhealthy"):
            msg = str(data.get("message") or data.get("error") or f"Status reported '{raw_status}'")
            issues.append(
                DetectedIssue(
                    "json_status",
                    AlertSeverity.CRITICAL,
                    f"{panel.name}: Panel Reported Issue",
                    msg,
                    metrics,
                )
            )
            return CheckOutcome(
                status=PanelStatus.DOWN,
                latency_ms=latency_ms,
                error=msg,
                metrics=metrics,
                issues=issues,
            )

        if status_str in ("warning", "degraded", "warn"):
            msg = str(data.get("message") or f"Status reported '{raw_status}'")
            issues.append(
                DetectedIssue(
                    "json_warn",
                    AlertSeverity.WARNING,
                    f"{panel.name}: Degraded State",
                    msg,
                    metrics,
                )
            )
            return CheckOutcome(
                status=PanelStatus.WARNING,
                latency_ms=latency_ms,
                metrics=metrics,
                issues=issues,
            )

        # Also inspect optional nested alerts list if the external panel provides one
        ext_alerts = data.get("alerts") if isinstance(data, dict) else None
        if isinstance(ext_alerts, list):
            for idx, item in enumerate(ext_alerts[:10]):
                if isinstance(item, dict):
                    sev_raw = str(item.get("severity", "warning")).lower()
                    sev = (
                        AlertSeverity.CRITICAL
                        if sev_raw in ("critical", "error", "fatal", "down")
                        else AlertSeverity.WARNING
                    )
                    title = str(item.get("title") or item.get("name") or f"External Alert #{idx+1}")
                    msg = str(item.get("message") or title)
                    issues.append(DetectedIssue(f"ext:{idx}:{title}", sev, f"{panel.name}: {title}", msg, item))

        has_crit = any(i.severity == AlertSeverity.CRITICAL for i in issues)
        has_warn = any(i.severity == AlertSeverity.WARNING for i in issues)
        status = (
            PanelStatus.DOWN if has_crit else (PanelStatus.WARNING if has_warn else PanelStatus.UP)
        )
        return CheckOutcome(status=status, latency_ms=latency_ms, metrics=metrics, issues=issues)
    except Exception as exc:
        latency_ms = round((time.perf_counter() - start) * 1000, 1)
        err = f"{type(exc).__name__}: {exc}"
        issues.append(
            DetectedIssue(
                "unreachable",
                AlertSeverity.CRITICAL,
                f"{panel.name}: JSON Panel Unreachable",
                f"Failed to query {url}: {err}",
            )
        )
        return CheckOutcome(
            status=PanelStatus.DOWN,
            latency_ms=latency_ms,
            error=err,
            issues=issues,
        )
    finally:
        if owns_client:
            await client.aclose()


async def check_proxmox(
    panel: PanelOut, settings: SettingsModel, client: Optional[httpx.AsyncClient] = None
) -> CheckOutcome:
    cfg = panel.config or {}
    base_url = (panel.url or "").strip().rstrip("/")
    token_id = (cfg.get("token_id") or "").strip()
    api_token = (cfg.get("api_token") or "").strip()
    watch_stopped_vms = bool(cfg.get("watch_stopped_vms", False))

    if not base_url:
        return CheckOutcome(
            status=PanelStatus.DOWN,
            error="Proxmox VE URL not configured",
            issues=[
                DetectedIssue(
                    "config",
                    AlertSeverity.CRITICAL,
                    f"{panel.name}: Missing Proxmox URL",
                    "Set the Proxmox VE URL (e.g. https://pve1.yourdomain.com:8006).",
                )
            ],
        )

    owns_client = client is None
    if owns_client:
        client = _build_client(panel)

    start = time.perf_counter()
    issues: List[DetectedIssue] = []
    metrics: Dict[str, Any] = {}

    try:
        if not token_id or not api_token:
            resp = await client.get(base_url)
            latency_ms = round((time.perf_counter() - start) * 1000, 1)
            if resp.status_code >= 500:
                msg = f"Proxmox web UI returned HTTP {resp.status_code}"
                issues.append(
                    DetectedIssue(
                        "panel_http",
                        AlertSeverity.CRITICAL,
                        f"{panel.name}: Proxmox Error (HTTP {resp.status_code})",
                        msg,
                    )
                )
                return CheckOutcome(
                    status=PanelStatus.DOWN,
                    latency_ms=latency_ms,
                    error=msg,
                    metrics={"http_status": resp.status_code, "auth_configured": False},
                    issues=issues,
                )
            issues.append(
                DetectedIssue(
                    "missing_creds",
                    AlertSeverity.INFO,
                    f"{panel.name}: Reachable (API Token not set)",
                    "Proxmox web UI responded, but Token ID and Secret are needed to read nodes, RAM, CPU, and VMs/CTs.",
                )
            )
            return CheckOutcome(
                status=PanelStatus.WARNING,
                latency_ms=latency_ms,
                metrics={"http_status": resp.status_code, "auth_configured": False},
                issues=issues,
            )

        headers = {"Authorization": f"PVEAPIToken={token_id}={api_token}"}
        resp = await client.get(f"{base_url}/api2/json/cluster/resources", headers=headers)
        latency_ms = round((time.perf_counter() - start) * 1000, 1)
        resp.raise_for_status()
        payload = resp.json()
        items = payload.get("data") or []

        nodes_total = 0
        nodes_online = 0
        offline_nodes: List[str] = []
        max_cpu_pct = 0.0
        max_ram_pct = 0.0
        max_disk_pct = 0.0
        vms_total = 0
        vms_running = 0
        stopped_vms: List[str] = []

        for item in items:
            if not isinstance(item, dict):
                continue
            rtype = item.get("type")
            if rtype == "node":
                nodes_total += 1
                node_name = str(item.get("node") or item.get("id") or "node")
                if str(item.get("status", "")).lower() == "online":
                    nodes_online += 1
                else:
                    offline_nodes.append(node_name)

                cpu_val = _to_float(item.get("cpu"))
                if cpu_val is not None:
                    cpu_pct = round(cpu_val * 100, 1)
                    max_cpu_pct = max(max_cpu_pct, cpu_pct)

                mem = _to_float(item.get("mem"))
                maxmem = _to_float(item.get("maxmem"))
                if mem is not None and maxmem and maxmem > 0:
                    max_ram_pct = max(max_ram_pct, round((mem / maxmem) * 100, 1))

                disk = _to_float(item.get("disk"))
                maxdisk = _to_float(item.get("maxdisk"))
                if disk is not None and maxdisk and maxdisk > 0:
                    max_disk_pct = max(max_disk_pct, round((disk / maxdisk) * 100, 1))

            elif rtype in ("qemu", "lxc"):
                if item.get("template") == 1:
                    continue
                vms_total += 1
                vm_label = str(item.get("name") or f"{rtype}/{item.get('vmid')}")
                if str(item.get("status", "")).lower() == "running":
                    vms_running += 1
                else:
                    stopped_vms.append(vm_label)

            elif rtype == "storage":
                disk = _to_float(item.get("disk"))
                maxdisk = _to_float(item.get("maxdisk"))
                if disk is not None and maxdisk and maxdisk > 0:
                    max_disk_pct = max(max_disk_pct, round((disk / maxdisk) * 100, 1))

        metrics.update(
            {
                "nodes_total": nodes_total,
                "nodes_online": nodes_online,
                "offline_nodes": offline_nodes,
                "vms_total": vms_total,
                "vms_running": vms_running,
                "stopped_vms_count": len(stopped_vms),
                "stopped_vms": stopped_vms[:15],
                "cpu_pct": max_cpu_pct,
                "ram_pct": max_ram_pct,
                "disk_pct": max_disk_pct,
            }
        )

        if offline_nodes:
            issues.append(
                DetectedIssue(
                    "offline_nodes",
                    AlertSeverity.CRITICAL,
                    f"{panel.name}: Proxmox Node(s) Offline",
                    f"Offline node(s): {', '.join(offline_nodes)}",
                    {"offline_nodes": offline_nodes},
                )
            )
        if watch_stopped_vms and stopped_vms:
            issues.append(
                DetectedIssue(
                    "stopped_vms",
                    AlertSeverity.WARNING,
                    f"{panel.name}: {len(stopped_vms)} VM/CT Stopped",
                    f"Stopped QEMU/LXC guests: {', '.join(stopped_vms[:10])}",
                    {"stopped_vms": stopped_vms},
                )
            )
        if max_disk_pct >= settings.disk_critical_pct:
            issues.append(
                DetectedIssue(
                    "disk",
                    AlertSeverity.CRITICAL,
                    f"{panel.name}: Proxmox Storage Critical ({max_disk_pct}%)",
                    f"Max Proxmox node/storage disk usage is {max_disk_pct}%.",
                    {"disk_pct": max_disk_pct},
                )
            )
        elif max_disk_pct >= settings.disk_warning_pct:
            issues.append(
                DetectedIssue(
                    "disk",
                    AlertSeverity.WARNING,
                    f"{panel.name}: Proxmox Storage High ({max_disk_pct}%)",
                    f"Max Proxmox node/storage disk usage is {max_disk_pct}%.",
                    {"disk_pct": max_disk_pct},
                )
            )
        if max_ram_pct >= settings.ram_critical_pct:
            issues.append(
                DetectedIssue(
                    "ram",
                    AlertSeverity.CRITICAL,
                    f"{panel.name}: Proxmox RAM Critical ({max_ram_pct}%)",
                    f"Max Proxmox node RAM usage is {max_ram_pct}%.",
                    {"ram_pct": max_ram_pct},
                )
            )
        elif max_ram_pct >= settings.ram_warning_pct:
            issues.append(
                DetectedIssue(
                    "ram",
                    AlertSeverity.WARNING,
                    f"{panel.name}: Proxmox RAM High ({max_ram_pct}%)",
                    f"Max Proxmox node RAM usage is {max_ram_pct}%.",
                    {"ram_pct": max_ram_pct},
                )
            )

        has_crit = any(i.severity == AlertSeverity.CRITICAL for i in issues)
        has_warn = any(i.severity == AlertSeverity.WARNING for i in issues)
        status = (
            PanelStatus.DOWN if has_crit else (PanelStatus.WARNING if has_warn else PanelStatus.UP)
        )
        return CheckOutcome(status=status, latency_ms=latency_ms, metrics=metrics, issues=issues)
    except Exception as exc:
        latency_ms = round((time.perf_counter() - start) * 1000, 1)
        err = f"{type(exc).__name__}: {exc}"
        issues.append(
            DetectedIssue(
                "unreachable",
                AlertSeverity.CRITICAL,
                f"{panel.name}: Proxmox Unreachable",
                f"Failed to query {base_url}: {err}",
            )
        )
        return CheckOutcome(
            status=PanelStatus.DOWN,
            latency_ms=latency_ms,
            error=err,
            metrics=metrics,
            issues=issues,
        )
    finally:
        if owns_client:
            await client.aclose()


async def run_panel_check(
    panel: PanelOut, settings: SettingsModel, client: Optional[httpx.AsyncClient] = None
) -> CheckOutcome:
    if panel.panel_type == PanelType.WEBSITE:
        return await check_website(panel, settings, client=client)
    if panel.panel_type == PanelType.TCP_PORT:
        return await check_tcp_port(panel)
    if panel.panel_type == PanelType.VIRTUALIZOR:
        return await check_virtualizor(panel, settings, client=client)
    if panel.panel_type == PanelType.CPANEL_WHM:
        return await check_cpanel_whm(panel, settings, client=client)
    if panel.panel_type == PanelType.PROXMOX:
        return await check_proxmox(panel, settings, client=client)
    if panel.panel_type == PanelType.CUSTOM_JSON:
        return await check_custom_json(panel, settings, client=client)
    # Webhook panels are push-based; checking them returns their current stored state
    return CheckOutcome(
        status=panel.status if panel.status != PanelStatus.UNKNOWN else PanelStatus.UP,
        metrics=panel.last_metrics or {"mode": "push_webhook"},
    )
