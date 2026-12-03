"""Cloudflare-powered bandwidth & bufferbloat speed test with traffic budget caps."""

from __future__ import annotations

import asyncio
import os
import statistics
import time
from collections.abc import Awaitable, Callable
from typing import Any

from ..config import MonitorConfig
from ..db import utc_now_iso
from ..http_client import create_async_client

ProgressCallback = Callable[[dict[str, Any]], Awaitable[None]]

SPEEDTEST_PRESETS: dict[str, dict[str, Any]] = {
    "light": {
        "name": "省流档",
        "approx_mb": 8,
        "down_streams": 2,
        "down_bytes_per_stream": 3_000_000,  # 6 MB total down
        "up_streams": 1,
        "up_bytes_per_stream": 2_000_000,  # 2 MB total up
        "timeout_sec": 20.0,
    },
    "standard": {
        "name": "标准档",
        "approx_mb": 25,
        "down_streams": 4,
        "down_bytes_per_stream": 5_000_000,  # 20 MB total down
        "up_streams": 2,
        "up_bytes_per_stream": 2_500_000,  # 5 MB total up
        "timeout_sec": 28.0,
    },
    "full": {
        "name": "精准档",
        "approx_mb": 60,
        "down_streams": 4,
        "down_bytes_per_stream": 11_000_000,  # 44 MB total down
        "up_streams": 2,
        "up_bytes_per_stream": 8_000_000,  # 16 MB total up
        "timeout_sec": 35.0,
    },
}


def _bufferbloat_grade(unloaded_ms: float | None, loaded_down: float | None, loaded_up: float | None) -> tuple[str, float | None]:
    if unloaded_ms is None:
        return "N/A", None
    increases = []
    if loaded_down is not None:
        increases.append(max(0.0, loaded_down - unloaded_ms))
    if loaded_up is not None:
        increases.append(max(0.0, loaded_up - unloaded_ms))
    if not increases:
        return "N/A", None
    worst_delta = round(max(increases), 1)
    if worst_delta < 10:
        return "A+", worst_delta
    if worst_delta < 35:
        return "A", worst_delta
    if worst_delta < 75:
        return "B", worst_delta
    if worst_delta < 180:
        return "C", worst_delta
    if worst_delta < 350:
        return "D", worst_delta
    return "F", worst_delta


async def _measure_loaded_latency(
    config: MonitorConfig,
    stop_event: asyncio.Event,
    samples_out: list[float],
) -> None:
    """Measure RTT while download/upload transfer saturates the link."""
    async with create_async_client(config, channel="proxy", timeout=6.0) as client:
        # Warm up one connection
        try:
            await client.get("https://speed.cloudflare.com/__down?bytes=0")
        except Exception:
            pass
        while not stop_event.is_set():
            t0 = time.perf_counter()
            try:
                resp = await client.get("https://speed.cloudflare.com/__down?bytes=0")
                if resp.status_code < 500:
                    samples_out.append((time.perf_counter() - t0) * 1000.0)
            except Exception:
                pass
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=0.4)
            except asyncio.TimeoutError:
                continue


async def run_speed_test(
    config: MonitorConfig,
    preset_name: str = "standard",
    trigger: str = "manual",
    progress_cb: ProgressCallback | None = None,
) -> dict[str, Any]:
    """Execute download, upload, unloaded latency, and loaded latency (bufferbloat) tests."""
    ts = utc_now_iso()
    preset_key = preset_name if preset_name in SPEEDTEST_PRESETS else "standard"
    preset = SPEEDTEST_PRESETS[preset_key]

    async def emit(payload: dict[str, Any]) -> None:
        if progress_cb is not None:
            try:
                await progress_cb(payload)
            except Exception:
                pass

    cf_colo: str | None = None
    exit_ip: str | None = None
    unloaded_samples: list[float] = []
    down_curve: list[dict[str, float]] = []
    up_curve: list[dict[str, float]] = []
    total_down_bytes = 0
    total_up_bytes = 0
    error_msg: str | None = None

    await emit({"phase": "latency", "pct": 5, "message": "正在测量空载延迟与边缘节点..."})

    # Phase 1: Unloaded Latency + Trace
    try:
        async with create_async_client(config, channel="proxy", timeout=10.0) as client:
            # Fetch Cloudflare trace for exit IP & colo
            try:
                trace_resp = await client.get("https://1.1.1.1/cdn-cgi/trace")
                if trace_resp.status_code == 200:
                    for line in trace_resp.text.splitlines():
                        if line.startswith("ip="):
                            exit_ip = line.split("=", 1)[1].strip()
                        elif line.startswith("colo="):
                            cf_colo = line.split("=", 1)[1].strip()
            except Exception:
                pass

            for i in range(6):
                t0 = time.perf_counter()
                resp = await client.get("https://speed.cloudflare.com/__down?bytes=0")
                elapsed = (time.perf_counter() - t0) * 1000.0
                if not cf_colo:
                    ray = resp.headers.get("cf-ray", "")
                    if "-" in ray:
                        cf_colo = ray.rsplit("-", 1)[-1].upper()
                # Skip first cold handshake from warm unloaded latency
                if i >= 1 and resp.status_code < 500:
                    unloaded_samples.append(elapsed)
                await asyncio.sleep(0.08)
    except Exception as exc:
        error_msg = f"测速连接失败: {type(exc).__name__}: {exc}"
        await emit({"phase": "error", "pct": 100, "message": error_msg})
        return {
            "ts": ts,
            "trigger": trigger,
            "preset": preset_key,
            "preset_label": preset["name"],
            "download_mbps": None,
            "upload_mbps": None,
            "unloaded_ms": None,
            "unloaded_jitter_ms": None,
            "loaded_down_ms": None,
            "loaded_up_ms": None,
            "bufferbloat_grade": "N/A",
            "bufferbloat_delta_ms": None,
            "bytes_used": 0,
            "cf_colo": cf_colo,
            "exit_ip": exit_ip,
            "down_curve": [],
            "up_curve": [],
            "error": error_msg,
        }

    unloaded_ms = round(statistics.mean(unloaded_samples), 1) if unloaded_samples else None
    unloaded_jitter_ms = (
        round(
            statistics.mean(
                [abs(unloaded_samples[i] - unloaded_samples[i - 1]) for i in range(1, len(unloaded_samples))]
            ),
            1,
        )
        if len(unloaded_samples) >= 2
        else 0.0
    )

    await emit(
        {
            "phase": "download",
            "pct": 15,
            "unloaded_ms": unloaded_ms,
            "cf_colo": cf_colo,
            "message": f"正在多线程下载测速（{preset['name']}，目标约 {preset['down_streams'] * preset['down_bytes_per_stream'] // 1_000_000} MB）...",
        }
    )

    # Phase 2: Multi-stream Download + Concurrent Loaded Latency
    target_down_bytes = preset["down_streams"] * preset["down_bytes_per_stream"]
    down_stop_lat = asyncio.Event()
    loaded_down_samples: list[float] = []
    lat_task_down = asyncio.create_task(_measure_loaded_latency(config, down_stop_lat, loaded_down_samples))

    down_start = time.perf_counter()
    down_bytes_lock = asyncio.Lock()
    last_emit_time = down_start
    last_emit_bytes = 0

    async def _down_worker(stream_bytes: int) -> None:
        nonlocal total_down_bytes, last_emit_time, last_emit_bytes, cf_colo
        url = f"https://speed.cloudflare.com/__down?bytes={stream_bytes}"
        async with create_async_client(config, channel="proxy", timeout=preset["timeout_sec"]) as client:
            try:
                async with client.stream("GET", url) as resp:
                    if not cf_colo:
                        ray = resp.headers.get("cf-ray", "")
                        if "-" in ray:
                            cf_colo = ray.rsplit("-", 1)[-1].upper()
                    async for chunk in resp.aiter_bytes(chunk_size=65536):
                        n = len(chunk)
                        now = time.perf_counter()
                        async with down_bytes_lock:
                            total_down_bytes += n
                            if now - last_emit_time >= 0.35:
                                interval_dt = now - last_emit_time
                                inst_mbps = ((total_down_bytes - last_emit_bytes) * 8.0) / (interval_dt * 1_000_000.0)
                                elapsed_s = now - down_start
                                avg_mbps = (total_down_bytes * 8.0) / (max(elapsed_s, 0.05) * 1_000_000.0)
                                down_curve.append({"t": round(elapsed_s, 2), "mbps": round(inst_mbps, 2)})
                                pct = 15 + min(45, int((total_down_bytes / max(1, target_down_bytes)) * 45))
                                last_emit_time = now
                                last_emit_bytes = total_down_bytes
                                await emit(
                                    {
                                        "phase": "download",
                                        "pct": pct,
                                        "live_mbps": round(avg_mbps, 2),
                                        "inst_mbps": round(inst_mbps, 2),
                                        "bytes_used": total_down_bytes,
                                        "message": f"下载测速中: {avg_mbps:.1f} Mbps",
                                    }
                                )
            except Exception:
                pass

    try:
        await asyncio.wait_for(
            asyncio.gather(*[_down_worker(preset["down_bytes_per_stream"]) for _ in range(preset["down_streams"])]),
            timeout=preset["timeout_sec"] + 2.0,
        )
    except asyncio.TimeoutError:
        pass
    finally:
        down_stop_lat.set()
        try:
            await asyncio.wait_for(lat_task_down, timeout=3.0)
        except Exception:
            lat_task_down.cancel()

    down_elapsed = max(0.05, time.perf_counter() - down_start)
    download_mbps = round((total_down_bytes * 8.0) / (down_elapsed * 1_000_000.0), 2) if total_down_bytes > 0 else 0.0
    loaded_down_ms = round(statistics.mean(loaded_down_samples), 1) if loaded_down_samples else None

    await emit(
        {
            "phase": "upload",
            "pct": 65,
            "download_mbps": download_mbps,
            "loaded_down_ms": loaded_down_ms,
            "bytes_used": total_down_bytes,
            "message": f"下载完成 ({download_mbps:.1f} Mbps)，正在上传测速...",
        }
    )

    # Phase 3: Upload + Concurrent Loaded Latency
    target_up_bytes = preset["up_streams"] * preset["up_bytes_per_stream"]
    up_stop_lat = asyncio.Event()
    loaded_up_samples: list[float] = []
    lat_task_up = asyncio.create_task(_measure_loaded_latency(config, up_stop_lat, loaded_up_samples))

    up_start = time.perf_counter()
    up_bytes_lock = asyncio.Lock()
    up_last_emit = up_start
    up_last_bytes = 0
    chunk_block = os.urandom(65536)

    async def _up_worker(stream_bytes: int) -> None:
        nonlocal total_up_bytes, up_last_emit, up_last_bytes

        async def _body_gen():
            nonlocal total_up_bytes, up_last_emit, up_last_bytes
            remaining = stream_bytes
            while remaining > 0:
                piece = chunk_block if remaining >= len(chunk_block) else chunk_block[:remaining]
                remaining -= len(piece)
                now = time.perf_counter()
                async with up_bytes_lock:
                    total_up_bytes += len(piece)
                    if now - up_last_emit >= 0.35:
                        dt = now - up_last_emit
                        inst = ((total_up_bytes - up_last_bytes) * 8.0) / (dt * 1_000_000.0)
                        elapsed_s = now - up_start
                        avg = (total_up_bytes * 8.0) / (max(elapsed_s, 0.05) * 1_000_000.0)
                        up_curve.append({"t": round(elapsed_s, 2), "mbps": round(inst, 2)})
                        pct = 65 + min(30, int((total_up_bytes / max(1, target_up_bytes)) * 30))
                        up_last_emit = now
                        up_last_bytes = total_up_bytes
                        await emit(
                            {
                                "phase": "upload",
                                "pct": pct,
                                "live_mbps": round(avg, 2),
                                "inst_mbps": round(inst, 2),
                                "bytes_used": total_down_bytes + total_up_bytes,
                                "message": f"上传测速中: {avg:.1f} Mbps",
                            }
                        )
                yield piece

        async with create_async_client(config, channel="proxy", timeout=preset["timeout_sec"]) as client:
            try:
                await client.post(
                    "https://speed.cloudflare.com/__up",
                    content=_body_gen(),
                    headers={"Content-Type": "application/octet-stream"},
                )
            except Exception:
                pass

    try:
        await asyncio.wait_for(
            asyncio.gather(*[_up_worker(preset["up_bytes_per_stream"]) for _ in range(preset["up_streams"])]),
            timeout=preset["timeout_sec"] + 2.0,
        )
    except asyncio.TimeoutError:
        pass
    finally:
        up_stop_lat.set()
        try:
            await asyncio.wait_for(lat_task_up, timeout=3.0)
        except Exception:
            lat_task_up.cancel()

    up_elapsed = max(0.05, time.perf_counter() - up_start)
    upload_mbps = round((total_up_bytes * 8.0) / (up_elapsed * 1_000_000.0), 2) if total_up_bytes > 0 else 0.0
    loaded_up_ms = round(statistics.mean(loaded_up_samples), 1) if loaded_up_samples else None

    grade, delta_ms = _bufferbloat_grade(unloaded_ms, loaded_down_ms, loaded_up_ms)
    total_bytes = total_down_bytes + total_up_bytes

    result = {
        "ts": ts,
        "trigger": trigger,
        "preset": preset_key,
        "preset_label": preset["name"],
        "download_mbps": download_mbps,
        "upload_mbps": upload_mbps,
        "unloaded_ms": unloaded_ms,
        "unloaded_jitter_ms": unloaded_jitter_ms,
        "loaded_down_ms": loaded_down_ms,
        "loaded_up_ms": loaded_up_ms,
        "bufferbloat_grade": grade,
        "bufferbloat_delta_ms": delta_ms,
        "bytes_used": total_bytes,
        "down_bytes": total_down_bytes,
        "up_bytes": total_up_bytes,
        "cf_colo": cf_colo,
        "exit_ip": exit_ip,
        "down_curve": down_curve,
        "up_curve": up_curve,
        "error": error_msg,
    }
    await emit({"phase": "done", "pct": 100, "message": "测速完成", "result": result})
    return result
