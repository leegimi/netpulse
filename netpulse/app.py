"""FastAPI web application, REST API, SSE live event stream, and Markdown report export."""

from __future__ import annotations

import asyncio
import re
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from . import __version__
from .config import MonitorConfig, detect_local_proxies
from .db import CanaryBusyError, CanaryCooldownError, DEFAULT_DB_PATH, Database
from .http_client import create_async_client
from .probes.agy_degrade import calibrate_agy_quota_snapshot
from .probes.speedtest import SPEEDTEST_PRESETS
from .quota.engine import (
    WINDOW_MINUTES,
    parse_agy_usage_all,
    parse_agy_usage_text,
    read_live_codex_rate_limits,
    try_read_local_agy_usage,
)
from .scheduler import MonitorScheduler
from .telemetry import as_utc

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"


class SpeedtestRequest(BaseModel):
    preset: str = "standard"


class IpCheckRequest(BaseModel):
    target_ip: str | None = None


class CanaryRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: Literal["codex", "antigravity", "both"]
    model: str | None = Field(default=None, max_length=128)
    effort: Literal["xhigh", "high", "medium", "low"] | None = None
    run_kind: Literal["canary", "calibration"] = "canary"


class ResetSignalsRefreshRequest(BaseModel):
    provider: Literal["codex", "antigravity", "both"] = "both"
    force: bool = False


class ResetSignalsAnalyzeRequest(BaseModel):
    provider: Literal["codex", "antigravity"]
    text: str = Field(min_length=2, max_length=2000)
    handle: str = Field(default="", max_length=40)


class AgyCalibrationRequest(BaseModel):
    remaining_pct: float
    window_type: str = "5h"
    minutes_to_reset: float | None = None
    observed_at_iso: str | None = None
    window_start_iso: str | None = None
    note: str = ""
    idempotency_key: str | None = Field(default=None, max_length=256)


class AgyQuotaSyncRequest(BaseModel):
    mode: Literal["auto", "manual"] = "auto"
    raw_text: str | None = Field(default=None, max_length=65_536)
    remaining_pct: float | None = None
    window_type: Literal["5h", "weekly"] = "5h"
    minutes_to_reset: float | None = None
    idempotency_key: str | None = Field(default=None, max_length=256)
    note: str = ""


def _is_loopback_client(host: str | None) -> bool:
    h = (host or "").strip().lower()
    return h in ("127.0.0.1", "::1", "localhost", "testclient", "")


def create_app(db_path: Path | str = DEFAULT_DB_PATH, start_scheduler: bool = True) -> FastAPI:
    db = Database(db_path=db_path)
    scheduler = MonitorScheduler(db)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await db.init()
        scheduler.config = await db.load_config()
        if start_scheduler:
            await scheduler.start()
        try:
            yield
        finally:
            await scheduler.stop()
            await db.close()

    app = FastAPI(title="NetPulse 网络节点监控面板", version=__version__, lifespan=lifespan)
    app.state.db = db
    app.state.scheduler = scheduler

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        if request.url.path == "/api/dual-monitor/canary-runs":
            return JSONResponse(status_code=422, content={"detail": "请检查盲考平台、模型与档位。"})
        if request.url.path.startswith("/api/agy/quota-calibration") or request.url.path == "/api/dual-monitor/agy/sync-quota":
            return JSONResponse(status_code=422, content={"detail": "请检查额度读数、窗口和时间格式。"})
        return await request_validation_exception_handler(request, exc)

    @app.middleware("http")
    async def lan_isolation_guard(request: Request, call_next):
        """Block non-loopback clients from accessing local NetPulse endpoints."""
        client_host = request.client.host if request.client else ""
        if not _is_loopback_client(client_host):
            return JSONResponse(
                status_code=403,
                content={"detail": "NetPulse is strictly bound to localhost (127.0.0.1)."},
            )
        return await call_next(request)

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {"ok": True, "version": __version__}

    @app.get("/api/overview")
    async def overview() -> dict[str, Any]:
        data = await db.get_overview()
        data["config"] = scheduler.config.public_dict()
        data["status"] = scheduler.get_status()
        data["speedtest_presets"] = SPEEDTEST_PRESETS
        data["dual_monitor"] = await scheduler.execute_dual_monitor(trigger="overview")
        data["reset_signals"] = await scheduler.get_reset_signals_cached()
        return data

    @app.get("/api/dual-monitor/reset-signals")
    async def get_reset_signals() -> dict[str, Any]:
        return await scheduler.get_reset_signals_cached()

    @app.post("/api/dual-monitor/reset-signals/refresh")
    async def refresh_reset_signals(req: ResetSignalsRefreshRequest | None = None) -> dict[str, Any]:
        body = req or ResetSignalsRefreshRequest()
        target = None if body.provider == "both" else body.provider
        return await scheduler.execute_reset_signals(provider=target, force=body.force)

    @app.post("/api/dual-monitor/reset-signals/analyze-text")
    async def analyze_reset_signal_text(req: ResetSignalsAnalyzeRequest) -> dict[str, Any]:
        return await scheduler.analyze_reset_signal_text(req.provider, req.text, handle=req.handle)

    @app.get("/api/dual-monitor/summary")
    async def dual_monitor_summary() -> dict[str, Any]:
        return await scheduler.execute_dual_monitor(trigger="api")

    @app.post("/api/dual-monitor/sync")
    async def dual_monitor_sync() -> dict[str, Any]:
        if scheduler.codex_dir is None:
            live_codex = await asyncio.to_thread(
                read_live_codex_rate_limits, scheduler.canary_binary_overrides.get("codex"),
            )
            if live_codex["supported"] and live_codex["observations"]:
                async with scheduler._dual_lock:
                    await db.commit_telemetry_batch([], [], live_codex["observations"])
        if scheduler.agy_dir is None:
            live_agy = await asyncio.to_thread(
                try_read_local_agy_usage, None, default_window="5h",
                agy_bin=scheduler.canary_binary_overrides.get("antigravity"),
            )
            if live_agy["supported"]:
                await save_agy_readings(live_agy.get("readings") or [live_agy])
        return await scheduler.execute_dual_monitor(trigger="manual", force=True)

    @app.post("/api/dual-monitor/codex/sync-quota")
    async def sync_codex_quota() -> dict[str, Any]:
        codex_bin = scheduler.canary_binary_overrides.get("codex")
        if scheduler.codex_dir is not None and codex_bin is None:
            return {"ok": False, "supported": False, "reason": "当前为离线目录模式，未配置实时 Codex CLI。"}
        live = await asyncio.to_thread(read_live_codex_rate_limits, codex_bin)
        if not live["supported"] or not live["observations"]:
            return {"ok": False, "supported": False, "reason": live.get("reason") or "未获取到 Codex 云端额度读数。"}
        async with scheduler._dual_lock:
            await db.commit_telemetry_batch([], [], live["observations"])
            summary = await scheduler._sync_dual_locked(force=True)
        return {"ok": True, "supported": True, "synced_windows": len(live["observations"]), "summary": summary}

    @app.post("/api/dual-monitor/canary-runs", status_code=202)
    async def trigger_canary(req: CanaryRunRequest):
        try:
            return await scheduler.execute_canary_batch(
                req.provider, model=req.model, effort=req.effort, run_kind=req.run_kind,
            )
        except CanaryBusyError as exc:
            raise HTTPException(status_code=409, detail="该平台正在盲考。") from exc
        except CanaryCooldownError as exc:
            return JSONResponse(
                status_code=429, headers={"Retry-After": str(exc.retry_after_sec)},
                content={"detail": "该平台仍在盲考冷却中。", "retry_after_sec": exc.retry_after_sec},
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="请检查盲考平台、模型与档位。") from exc

    @app.get("/api/dual-monitor/canary-runs")
    async def recent_canaries(
        provider: Literal["codex", "antigravity"] | None = None, limit: int = Query(default=120, ge=1, le=240),
    ) -> dict[str, Any]:
        items, controls = await asyncio.gather(db.get_canary_runs(provider, limit), scheduler.get_canary_status())
        return {"items": items, **controls}

    @app.get("/api/status")
    async def status() -> dict[str, Any]:
        return scheduler.get_status()

    @app.get("/api/config")
    async def get_config() -> dict[str, Any]:
        return scheduler.config.public_dict()

    @app.put("/api/config")
    async def update_config(payload: dict[str, Any]) -> dict[str, Any]:
        current = scheduler.config.model_dump()
        # Preserve existing secret API keys if client sends __KEEP__, or wipe on __CLEAR__
        for key_field in ("scamalytics_api_key", "abuseipdb_api_key", "ipqs_api_key", "ipinfo_token"):
            if key_field in payload:
                if payload[key_field] == "__KEEP__":
                    payload[key_field] = current.get(key_field, "")
                elif payload[key_field] == "__CLEAR__":
                    payload[key_field] = ""
        merged = {**current, **payload}
        new_cfg = MonitorConfig.model_validate(merged)
        saved = await scheduler.reload_config(new_cfg)
        return saved.public_dict()

    @app.get("/api/detect-proxies")
    async def detect_proxies() -> dict[str, Any]:
        return await detect_local_proxies()

    @app.get("/api/echo-headers")
    async def echo_headers(request: Request) -> dict[str, Any]:
        """Echo real HTTP headers sent by the user's browser (for Chrome Accept-Language/UA leak check)."""
        h = request.headers
        return {
            "accept_language": h.get("accept-language", ""),
            "user_agent": h.get("user-agent", ""),
            "sec_ch_ua": h.get("sec-ch-ua", ""),
            "sec_ch_ua_platform": h.get("sec-ch-ua-platform", ""),
            "sec_ch_ua_mobile": h.get("sec-ch-ua-mobile", ""),
            "dnt": h.get("dnt", ""),
        }

    @app.get("/api/history/latency")
    async def history_latency(hours: float = Query(default=24.0, ge=0.25, le=720.0)) -> dict[str, Any]:
        points = await db.get_latency_history(hours=hours)
        summary = await db.get_stats_summary(hours=hours)
        return {"hours": hours, "summary": summary, "points": points}

    @app.get("/api/history/speed")
    async def history_speed(limit: int = Query(default=50, ge=1, le=200)) -> dict[str, Any]:
        return {"items": await db.get_speed_history(limit=limit)}

    @app.get("/api/history/ip")
    async def history_ip(limit: int = Query(default=50, ge=1, le=200)) -> dict[str, Any]:
        return {"items": await db.get_ip_history(limit=limit)}

    @app.get("/api/history/dns")
    async def history_dns(limit: int = Query(default=30, ge=1, le=100)) -> dict[str, Any]:
        return {"items": await db.get_dns_history(limit=limit)}

    @app.get("/api/history/gpt-degrade")
    async def history_gpt_degrade(
        hours: float = Query(default=168.0, ge=1.0, le=720.0),
        limit: int = Query(default=200, ge=1, le=500),
    ) -> dict[str, Any]:
        return {"hours": hours, "items": await db.get_gpt_degrade_history(hours=hours, limit=limit)}

    @app.get("/api/history/agy-degrade")
    async def history_agy_degrade(
        hours: float = Query(default=168.0, ge=1.0, le=720.0),
        limit: int = Query(default=200, ge=1, le=500),
    ) -> dict[str, Any]:
        return {"hours": hours, "items": await db.get_agy_degrade_history(hours=hours, limit=limit)}

    @app.get("/api/agy/quota-calibration")
    async def get_agy_quota_calibration() -> dict[str, Any]:
        async with scheduler._dual_lock:
            await scheduler._sync_dual_locked()
            return db.dual_snapshot["calibration"]

    async def measure_agy_snapshot(req: AgyCalibrationRequest) -> dict[str, Any]:
        if not 0.0 <= req.remaining_pct <= 100.0:
            raise HTTPException(status_code=400, detail="剩余百分比必须在 0 到 100 之间")
        minutes = WINDOW_MINUTES.get(req.window_type)
        if minutes is None:
            raise HTTPException(status_code=400, detail="请选择 5h 或每周窗口")
        if req.minutes_to_reset is not None and not 0 <= req.minutes_to_reset <= minutes:
            raise HTTPException(status_code=400, detail="重置分钟数超出当前窗口")
        observed = as_utc(req.observed_at_iso) if req.observed_at_iso is not None else datetime.now(timezone.utc)
        if observed is None or observed > datetime.now(timezone.utc):
            raise HTTPException(status_code=400, detail="请输入有效的观测时间")
        if req.window_start_iso is not None:
            start = as_utc(req.window_start_iso)
            if start is None or start > observed:
                raise HTTPException(status_code=400, detail="请输入有效的窗口起点")
        return await asyncio.to_thread(
            calibrate_agy_quota_snapshot,
            remaining_pct=req.remaining_pct, window_type=req.window_type, minutes_to_reset=req.minutes_to_reset,
            observed_at_iso=observed.isoformat(), window_start_iso=req.window_start_iso, agy_dir=scheduler.agy_dir,
        )

    async def save_agy_snapshot(req: AgyCalibrationRequest) -> tuple[dict, dict, dict]:
        async with scheduler._dual_lock:
            snapshot = await db.find_agy_quota_snapshot(req.idempotency_key) if req.idempotency_key else None
            if snapshot is None:
                reading = await measure_agy_snapshot(req)
                snap_id = await db.save_agy_quota_snapshot({**reading, "idempotency_key": req.idempotency_key})
                snapshot = await db.get_agy_quota_snapshot(snap_id)
                summary = await scheduler._publish_dual_locked()
            else:
                summary = await scheduler._sync_dual_locked()
            return snapshot, summary, db.dual_snapshot["calibration"]

    async def save_agy_readings(readings: list[dict[str, Any]]) -> tuple[dict, dict, dict, int]:
        async with scheduler._dual_lock:
            last_snapshot: dict[str, Any] = {}
            saved_count = 0
            any_new = False
            for item in readings:
                req_item = AgyCalibrationRequest(
                    remaining_pct=item["remaining_pct"], window_type=item["window_type"],
                    minutes_to_reset=item.get("minutes_to_reset"),
                    idempotency_key=item.get("idempotency_key"),
                    observed_at_iso=item.get("observed_at_iso"),
                )
                snapshot = await db.find_agy_quota_snapshot(req_item.idempotency_key) if req_item.idempotency_key else None
                if snapshot is None:
                    measured = await measure_agy_snapshot(req_item)
                    snap_id = await db.save_agy_quota_snapshot({**measured, "idempotency_key": req_item.idempotency_key})
                    snapshot = await db.get_agy_quota_snapshot(snap_id)
                    any_new = True
                last_snapshot = snapshot
                saved_count += 1
            summary = await scheduler._publish_dual_locked() if any_new else await scheduler._sync_dual_locked()
            return last_snapshot, summary, db.dual_snapshot["calibration"], saved_count

    @app.post("/api/dual-monitor/agy/sync-quota")
    async def sync_agy_quota(req: AgyQuotaSyncRequest) -> dict[str, Any]:
        pct, window, minutes = req.remaining_pct, req.window_type, req.minutes_to_reset
        idempotency_key, observed = req.idempotency_key, None
        if req.raw_text is not None:
            parsed_rows = parse_agy_usage_all(req.raw_text, window)
            if not parsed_rows:
                raise HTTPException(status_code=400, detail="未能解析 /usage 的额度读数")
            if len(parsed_rows) > 1 and minutes is None:
                readings = [
                    {**row, "idempotency_key": f"{idempotency_key}:{row['window_type']}" if idempotency_key else None}
                    for row in parsed_rows
                ]
                snapshot, summary, calibration, count = await save_agy_readings(readings)
                return {"ok": True, "synced_windows": count, "snapshot": snapshot,
                        "summary": summary, "calibration": calibration}
            reading = next((row for row in parsed_rows if row["window_type"] == window), parsed_rows[0])
            pct, window = reading["remaining_pct"], reading["window_type"]
            if minutes is None:
                minutes = reading["minutes_to_reset"]
        elif req.mode == "auto" and pct is None:
            reading = await asyncio.to_thread(
                try_read_local_agy_usage, scheduler.agy_dir, default_window=window,
                agy_bin=scheduler.canary_binary_overrides.get("antigravity"),
            )
            if not reading["supported"]:
                return {"ok": False, "fallback_required": True, "reason": reading["reason"]}
            if reading.get("readings"):
                snapshot, summary, calibration, count = await save_agy_readings(reading["readings"])
                return {"ok": True, "synced_windows": count, "snapshot": snapshot,
                        "summary": summary, "calibration": calibration}
            pct, window, minutes = (reading[name] for name in ("remaining_pct", "window_type", "minutes_to_reset"))
            idempotency_key, observed = reading["idempotency_key"], reading["observed_at_iso"]
        if pct is None:
            raise HTTPException(status_code=400, detail="请输入剩余百分比或 /usage 读数")
        snapshot, summary, calibration = await save_agy_snapshot(AgyCalibrationRequest(
            remaining_pct=pct, window_type=window, minutes_to_reset=minutes,
            idempotency_key=idempotency_key, observed_at_iso=observed,
        ))
        return {"ok": True, "snapshot": snapshot, "summary": summary, "calibration": calibration}

    @app.post("/api/agy/quota-calibration/preview")
    async def preview_agy_quota_calibration(req: AgyCalibrationRequest) -> dict[str, Any]:
        """Pure read-only calculation preview (NEVER writes to SQLite or alters averages)."""
        return {"preview": await measure_agy_snapshot(req)}

    @app.post("/api/agy/quota-calibration")
    async def add_agy_quota_calibration(req: AgyCalibrationRequest) -> dict[str, Any]:
        snapshot, summary, calibration = await save_agy_snapshot(req)
        return {"snapshot": snapshot, "dual_monitor": summary, **calibration}

    @app.delete("/api/agy/quota-calibration")
    async def clear_agy_quota_calibration() -> dict[str, Any]:
        async with scheduler._dual_lock:
            removed = await db.clear_all_agy_quota_snapshots()
            summary = await scheduler._publish_dual_locked(bump_revision=bool(removed))
            return {"removed": removed, "dual_monitor": summary, **db.dual_snapshot["calibration"]}

    @app.delete("/api/agy/quota-calibration/{snap_id}")
    async def remove_agy_quota_calibration(snap_id: int) -> dict[str, Any]:
        async with scheduler._dual_lock:
            deleted = await db.delete_agy_quota_snapshot(snap_id)
            summary = await scheduler._publish_dual_locked(bump_revision=deleted)
            return {"deleted": deleted, "dual_monitor": summary, **db.dual_snapshot["calibration"]}

    @app.get("/api/events")
    async def get_events(limit: int = Query(default=80, ge=1, le=300)) -> dict[str, Any]:
        return {"items": await db.get_events(limit=limit)}

    # ---------------- Manual Triggers ----------------

    @app.post("/api/run/latency")
    async def trigger_latency() -> dict[str, Any]:
        return await scheduler.execute_latency()

    @app.post("/api/run/ip")
    async def trigger_ip(req: IpCheckRequest | None = None) -> dict[str, Any]:
        target_ip = req.target_ip if req else None
        return await scheduler.execute_ip_quality(trigger="manual", target_ip=target_ip)

    @app.post("/api/run/dns")
    async def trigger_dns() -> dict[str, Any]:
        return await scheduler.execute_dns_leak(trigger="manual")

    @app.post("/api/run/unlock")
    async def trigger_unlock() -> dict[str, Any]:
        return await scheduler.execute_unlock()

    @app.post("/api/run/ai")
    async def trigger_ai() -> dict[str, Any]:
        return await scheduler.execute_ai_readiness()

    @app.post("/api/run/gpt-degrade")
    async def trigger_gpt_degrade() -> dict[str, Any]:
        return await scheduler.execute_gpt_degrade(trigger="manual")

    @app.post("/api/run/agy-degrade")
    async def trigger_agy_degrade() -> dict[str, Any]:
        return await scheduler.execute_agy_degrade(trigger="manual")

    @app.post("/api/run/speedtest")
    async def trigger_speedtest(req: SpeedtestRequest) -> dict[str, Any]:
        if scheduler.running_flags["speedtest"]:
            return {"started": False, "busy": True, "message": "测速任务正在运行中"}
        asyncio.create_task(scheduler.execute_speedtest(preset=req.preset, trigger="manual"))
        return {"started": True, "busy": False, "preset": req.preset}

    @app.post("/api/run/full-audit")
    async def trigger_full_audit() -> dict[str, Any]:
        return await scheduler.execute_full_audit()

    # ---------------- Live SSE Stream ----------------

    @app.get("/api/stream")
    async def sse_stream() -> StreamingResponse:
        queue = scheduler.subscribe()

        async def _event_generator():
            try:
                yield f"event: hello\ndata: {{\"version\": \"{__version__}\"}}\n\n"
                while True:
                    try:
                        msg = await asyncio.wait_for(queue.get(), timeout=20.0)
                        yield msg
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
            except asyncio.CancelledError:
                pass
            finally:
                scheduler.unsubscribe(queue)

        return StreamingResponse(
            _event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # ---------------- Markdown Diagnostic Export ----------------

    @app.get("/api/export/report")
    async def export_markdown_report() -> PlainTextResponse:
        ov = await db.get_overview()
        cfg = scheduler.config
        ip_r = ov.get("latest_ip") or {}
        lat_r = ov.get("latest_latency") or {}
        spd_r = ov.get("latest_speed") or {}
        dns_r = ov.get("latest_dns") or {}
        unl_r = ov.get("latest_unlock") or {}
        ai_r = ov.get("latest_ai") or {}
        gpt_r = ov.get("latest_gpt_degrade") or {}
        agy_r = ov.get("latest_agy_degrade") or {}
        s24 = ov.get("stats_24h") or {}

        lines = [
            f"# NetPulse 节点体检报告 - {cfg.node_name}",
            "",
            f"- 代理模式: `{cfg.proxy_mode}` (`{cfg.effective_proxy_url() or '直连/TUN'}`)",
            f"- 24h 可用率: `{s24.get('uptime_pct', 'N/A')}%` | 平均延迟: `{s24.get('avg_latency_ms', 'N/A')} ms` | P95: `{s24.get('p95_latency_ms', 'N/A')} ms` | 平均丢包: `{s24.get('avg_loss_pct', 'N/A')}%`",
            f"- 24h 出口 IP 变化次数: `{s24.get('ip_changes', 0)}` | 唯一 IP: `{', '.join(s24.get('unique_exit_ips') or []) or 'N/A'}`",
            "",
            "## 1. IP 纯净度与属性",
            f"- 出口 IPv4: `{ip_r.get('proxy_ipv4', 'N/A')}` | IPv6: `{ip_r.get('proxy_ipv6') or '未启用'}`",
            f"- 归属地: `{ip_r.get('country', '')} {ip_r.get('city', '')} ({ip_r.get('country_code', '')})` | ASN: `{ip_r.get('asn', 'N/A')}` | ISP: `{ip_r.get('isp', 'N/A')}`",
            f"- 类型: `{ip_r.get('ip_type_label', 'N/A')}` | 属性: `{ip_r.get('native_label', 'N/A')}`",
            f"- 权威风控分: **{ip_r.get('fraud_risk_score', 'N/A')}/100** ({ip_r.get('risk_level', 'N/A')}) | DNSBL 命中: `{ip_r.get('dnsbl_listed', 0)}/{ip_r.get('dnsbl_checked', 0)}`",
            f"- Scamalytics: `{(ip_r.get('authoritative') or {}).get('scamalytics', {}).get('score', 'N/A')}/100 ({(ip_r.get('authoritative') or {}).get('scamalytics', {}).get('risk', '-')})` | AbuseIPDB: `{(ip_r.get('authoritative') or {}).get('abuseipdb', {}).get('abuseConfidenceScore', '未配置')}` | IPQS: `{(ip_r.get('authoritative') or {}).get('ipqs', {}).get('fraud_score', '未配置')}`",
            "",
            "## 2. 延迟与带宽测速",
            f"- 最新延迟: `{lat_r.get('proxy_avg_ms', 'N/A')} ms` | 抖动: `{lat_r.get('proxy_jitter_ms', 'N/A')} ms` | 丢包: `{lat_r.get('proxy_loss_pct', 'N/A')}%` | 稳定度: `{lat_r.get('stability_score', 'N/A')}/100`",
            f"- 最新测速: 下载 `{spd_r.get('download_mbps', 'N/A')} Mbps` / 上传 `{spd_r.get('upload_mbps', 'N/A')} Mbps` | 空载 `{spd_r.get('unloaded_ms', 'N/A')} ms` / 负载下行 `{spd_r.get('loaded_down_ms', 'N/A')} ms` (Bufferbloat `{spd_r.get('bufferbloat_grade', 'N/A')}`)",
            "",
            "## 3. DNS 泄露检测",
            f"- 判定: `{dns_r.get('verdict', 'N/A')}` | {dns_r.get('summary', '尚未检测')}",
            "",
            "## 4. AI 专项友好度（防降智 / 防封号）",
            f"- 综合评级: **{ai_r.get('overall_grade', 'N/A')}** ({ai_r.get('overall_score', 'N/A')}/100)",
            f"- ChatGPT / OpenAI: `{(ai_r.get('openai') or {}).get('grade', 'N/A')}` ({(ai_r.get('openai') or {}).get('score', 'N/A')}/100) | 出口 `{(ai_r.get('openai') or {}).get('exit_ip', 'N/A')}` | PoW 难度 `{((ai_r.get('openai') or {}).get('sentinel') or {}).get('pow', {}).get('label', 'N/A')}`",
            f"- Claude / Anthropic: `{(ai_r.get('claude') or {}).get('grade', 'N/A')}` ({(ai_r.get('claude') or {}).get('score', 'N/A')}/100) | 出口 `{(ai_r.get('claude') or {}).get('exit_ip', 'N/A')}`",
            f"- Google / 反重力 / Gemini: `{(ai_r.get('google_ai') or {}).get('grade', 'N/A')}` ({(ai_r.get('google_ai') or {}).get('score', 'N/A')}/100) | 官方归属 `{(ai_r.get('google_ai') or {}).get('country_version', 'N/A')}`",
            "",
            "## 4.5 GPT / Codex 降智与真实模型监测",
            f"- 综合判定: `{(gpt_r.get('verdict') or {}).get('overall_title', '尚未检测')}` (健康分 `{gpt_r.get('health_score', 'N/A')}/100`)",
            f"- Sentinel PoW 难度: `0x{gpt_r.get('pow_difficulty_hex') or 'N/A'}` (约 `{gpt_r.get('pow_expected_hashes', 'N/A')}` 次哈希) | 默认配置模型: `{(gpt_r.get('codex') or {}).get('configured_model') or 'N/A'}`",
            f"- 主对话推理深度占比: `{(gpt_r.get('codex') or {}).get('avg_main_reasoning_pct', 'N/A')}%` | 周额度已用: `{(((gpt_r.get('codex') or {}).get('rate_limits') or {}).get('secondary_7d') or {}).get('used_percent', 'N/A')}%`",
            "",
            "## 4.6 Antigravity / 反重力 降智与额度消耗监测",
            f"- 综合判定: `{(agy_r.get('verdict') or {}).get('overall_title', '尚未检测')}` (健康分 `{agy_r.get('health_score', 'N/A')}/100`)",
            f"- Google 官方归属: `{agy_r.get('google_country') or 'N/A'}` | 最新主对话模型: `{agy_r.get('latest_main_model') or 'N/A'}` | 思考触发率: `{agy_r.get('thinking_pct', 'N/A')}%`",
            f"- 近 5h API 等值: `${agy_r.get('burn_5h_usd', 'N/A')}` | 累计历史 API 等值: `${agy_r.get('burn_all_usd', 'N/A')}` | 5h 缓存命中率: `{agy_r.get('cache_hit_5h_pct', 'N/A')}%` | 5h 缓存失血重算: `{agy_r.get('cold_rebills_5h', 0)}` 次",
            "",
            "## 5. AI 与流媒体解锁",
        ]
        for item in unl_r.get("items") or []:
            lines.append(f"- {item['name']}: `{item['status']}` ({item.get('region') or '-'}) — {item.get('detail', '')}")

        return PlainTextResponse("\n".join(lines), media_type="text/markdown; charset=utf-8")

    return app


app = create_app()
