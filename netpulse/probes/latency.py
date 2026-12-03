"""Multi-target latency, jitter, packet/request loss, and stability probe."""

from __future__ import annotations

import asyncio
import statistics
import time
from typing import Any

from ..config import LatencyTarget, MonitorConfig
from ..db import utc_now_iso
from ..http_client import create_async_client


def _parse_cf_trace(body: str) -> dict[str, str]:
    info: dict[str, str] = {}
    for line in body.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            info[k.strip()] = v.strip()
    return info


async def _probe_target(target: LatencyTarget, config: MonitorConfig, samples: int) -> dict[str, Any]:
    channel = "direct" if target.channel == "direct" else "proxy"
    latencies: list[float] = []
    first_ms: float | None = None
    last_error: str | None = None
    status_code: int | None = None
    cf_colo: str | None = None
    trace_ip: str | None = None

    async with create_async_client(config, channel=channel, timeout=7.5, follow_redirects=False) as client:
        for idx in range(samples):
            start = time.perf_counter()
            try:
                resp = await client.get(target.url)
                elapsed_ms = (time.perf_counter() - start) * 1000.0
                status_code = resp.status_code
                # Any valid HTTP response (even 401/403 on auth-gated endpoints) proves L4-L7 connectivity
                if resp.status_code < 500:
                    if idx == 0:
                        first_ms = round(elapsed_ms, 1)
                    latencies.append(elapsed_ms)

                    cf_ray = resp.headers.get("cf-ray", "")
                    if "-" in cf_ray and not cf_colo:
                        cf_colo = cf_ray.rsplit("-", 1)[-1].upper()
                    if "cdn-cgi/trace" in target.url and resp.status_code == 200 and not trace_ip:
                        trace = _parse_cf_trace(resp.text)
                        trace_ip = trace.get("ip") or None
                        cf_colo = trace.get("colo") or cf_colo
                else:
                    last_error = f"HTTP {resp.status_code}"
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {str(exc)[:100]}"

            if idx < samples - 1:
                await asyncio.sleep(0.12)

    succeeded = len(latencies)
    loss_pct = round(((samples - succeeded) / samples) * 100.0, 1) if samples > 0 else 100.0

    # Use warm samples (after initial TLS handshake) when at least 2 warm samples exist
    warm = latencies[1:] if len(latencies) >= 3 else latencies
    avg_ms = round(statistics.mean(warm), 1) if warm else None
    min_ms = round(min(warm), 1) if warm else None
    max_ms = round(max(warm), 1) if warm else None

    jitter_ms: float | None = None
    if len(warm) >= 2:
        diffs = [abs(warm[i] - warm[i - 1]) for i in range(1, len(warm))]
        jitter_ms = round(statistics.mean(diffs), 1)
    elif len(warm) == 1:
        jitter_ms = 0.0

    if succeeded == 0:
        status = "down"
    elif loss_pct > 0 or (avg_ms is not None and avg_ms > 450) or (jitter_ms is not None and jitter_ms > 80):
        status = "degraded"
    else:
        status = "healthy"

    return {
        "id": target.id,
        "name": target.name,
        "url": target.url,
        "channel": channel,
        "samples": samples,
        "succeeded": succeeded,
        "loss_pct": loss_pct,
        "first_ms": first_ms,
        "avg_ms": avg_ms,
        "min_ms": min_ms,
        "max_ms": max_ms,
        "jitter_ms": jitter_ms,
        "status_code": status_code,
        "status": status,
        "cf_colo": cf_colo,
        "trace_ip": trace_ip,
        "error": last_error if succeeded < samples else None,
    }


def _compute_stability_score(
    proxy_avg_ms: float | None,
    proxy_jitter_ms: float | None,
    proxy_loss_pct: float,
    down_targets: int,
    total_proxy_targets: int,
) -> int:
    if total_proxy_targets == 0 or proxy_avg_ms is None or proxy_loss_pct >= 100.0:
        return 0
    score = 100.0
    score -= min(65.0, proxy_loss_pct * 1.5)
    if proxy_avg_ms > 120.0:
        score -= min(22.0, (proxy_avg_ms - 120.0) / 18.0)
    if proxy_jitter_ms is not None and proxy_jitter_ms > 12.0:
        score -= min(20.0, (proxy_jitter_ms - 12.0) / 4.0)
    if down_targets > 0:
        score -= min(25.0, (down_targets / max(1, total_proxy_targets)) * 30.0)
    return max(0, min(100, int(round(score))))


async def run_latency_round(config: MonitorConfig) -> dict[str, Any]:
    """Run one complete latency/stability measurement round across all enabled targets."""
    ts = utc_now_iso()
    enabled = [t for t in config.latency_targets if t.enabled]
    samples = config.latency_samples

    results = await asyncio.gather(
        *[_probe_target(t, config, samples) for t in enabled],
        return_exceptions=False,
    )

    proxy_targets = [r for r in results if r["channel"] == "proxy"]
    direct_targets = [r for r in results if r["channel"] == "direct"]

    proxy_avgs = [r["avg_ms"] for r in proxy_targets if r["avg_ms"] is not None]
    proxy_jitters = [r["jitter_ms"] for r in proxy_targets if r["jitter_ms"] is not None]
    proxy_losses = [r["loss_pct"] for r in proxy_targets]

    direct_avgs = [r["avg_ms"] for r in direct_targets if r["avg_ms"] is not None]
    direct_losses = [r["loss_pct"] for r in direct_targets]

    proxy_avg_ms = round(statistics.mean(proxy_avgs), 1) if proxy_avgs else None
    proxy_jitter_ms = round(statistics.mean(proxy_jitters), 1) if proxy_jitters else None
    proxy_loss_pct = round(statistics.mean(proxy_losses), 1) if proxy_losses else 100.0

    direct_avg_ms = round(statistics.mean(direct_avgs), 1) if direct_avgs else None
    direct_loss_pct = round(statistics.mean(direct_losses), 1) if direct_losses else None

    down_proxy = sum(1 for r in proxy_targets if r["status"] == "down")
    stability_score = _compute_stability_score(
        proxy_avg_ms, proxy_jitter_ms, proxy_loss_pct, down_proxy, len(proxy_targets)
    )

    if proxy_avg_ms is None or proxy_loss_pct >= 100.0:
        status = "down"
    elif stability_score < 72 or proxy_loss_pct > 0 or down_proxy > 0:
        status = "degraded"
    else:
        status = "healthy"

    # Extract exit IP and Cloudflare POP if captured from trace/headers
    exit_ip = next((r["trace_ip"] for r in proxy_targets if r.get("trace_ip")), None)
    cf_colo = next((r["cf_colo"] for r in proxy_targets if r.get("cf_colo")), None)

    diagnosis = "代理链路通畅，延迟与抖动稳定"
    if status == "down":
        if direct_loss_pct is not None and direct_loss_pct >= 100.0:
            diagnosis = "本机基础网络异常（国内直连与代理通道均不可达）"
        else:
            diagnosis = "代理节点中断或本地代理端口未连通（本机直连正常）"
    elif status == "degraded":
        if down_proxy > 0:
            diagnosis = f"部分目标不可达（{down_proxy}/{len(proxy_targets)}），请检查节点路由或目标站点风控"
        elif proxy_loss_pct > 0:
            diagnosis = f"检测到请求丢包（{proxy_loss_pct}%），节点线路存在波动"
        elif proxy_jitter_ms and proxy_jitter_ms > 60:
            diagnosis = f"线路抖动偏高（{proxy_jitter_ms} ms），高峰期可能存在拥塞"
        else:
            diagnosis = f"代理延迟偏高（{proxy_avg_ms} ms），线路负载较重"

    return {
        "ts": ts,
        "proxy_avg_ms": proxy_avg_ms,
        "proxy_jitter_ms": proxy_jitter_ms,
        "proxy_loss_pct": proxy_loss_pct,
        "direct_avg_ms": direct_avg_ms,
        "direct_loss_pct": direct_loss_pct,
        "stability_score": stability_score,
        "status": status,
        "diagnosis": diagnosis,
        "exit_ip": exit_ip,
        "cf_colo": cf_colo,
        "proxy_mode": config.proxy_mode,
        "effective_proxy": config.effective_proxy_url() or "直连/TUN",
        "targets": results,
    }
