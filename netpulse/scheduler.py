"""Background scheduler, probe coordinator, alert generator, and SSE broadcaster."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .cognition.canary import (
    CANARY_EFFORTS, CLI_HINTS, DEFAULT_BUDGET_USD, DEFAULT_COOLDOWN_SEC, DEFAULT_TIMEOUT_SEC,
    PROVIDERS, RUN_KINDS, cooldown_remaining, generate_canary_bundle,
)
from .cognition.runners import canary_cli_availability, execute_canary_run, new_canary_run
from .config import MonitorConfig
from .db import CanaryBusyError, CanaryCooldownError, Database, utc_now_iso
from .dual_monitor import DEFAULT_BRIDGE_JSON_PATH, SYNC_INTERVAL_SEC, publish_summary_snapshot, sync_and_build_summary
from .probes.agy_degrade import run_agy_degrade_check
from .probes.ai_readiness import run_ai_readiness_audit
from .probes.dns_leak import run_dns_leak_test
from .probes.gpt_degrade import run_gpt_degrade_check
from .probes.ip_quality import quick_exit_ip_check, run_ip_quality_check
from .probes.latency import run_latency_round
from .probes.speedtest import run_speed_test
from .probes.unlock import run_unlock_probe
from .probes.x_reset_radar import (
    CACHE_SCHEMA_VERSION, CACHE_TTL_SEC, DEFAULT_PROVIDERS,
    analyze_pasted_post, extract_reset_timing, fetch_reset_signals,
)
from .telemetry import as_utc, effort_id, model_id
from .telemetry.agy import split_agy_model_effort
from .telemetry.codex import read_codex_config
from .telemetry.tail import make_event_key

logger = logging.getLogger(__name__)


class MonitorScheduler:
    def __init__(self, db: Database) -> None:
        self.db = db
        self.config: MonitorConfig = MonitorConfig()
        self._subscribers: set[asyncio.Queue[str]] = set()
        self._tasks: list[asyncio.Task[Any]] = []
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()

        # Per-probe locks so concurrent clicks don't collide
        self._latency_lock = asyncio.Lock()
        self._speed_lock = asyncio.Lock()
        self._ip_lock = asyncio.Lock()
        self._dns_lock = asyncio.Lock()
        self._unlock_lock = asyncio.Lock()
        self._ai_lock = asyncio.Lock()
        self._gpt_degrade_lock = asyncio.Lock()
        self._agy_degrade_lock = asyncio.Lock()
        self._dual_lock = asyncio.Lock()
        self._reset_signals_lock = asyncio.Lock()
        self._canary_locks = {provider: asyncio.Lock() for provider in PROVIDERS}
        self._canary_tasks: set[asyncio.Task[Any]] = set()
        self.canary_cooldown_sec: int = DEFAULT_COOLDOWN_SEC
        self.canary_budget_usd: float = DEFAULT_BUDGET_USD
        self.canary_timeout_sec: float = DEFAULT_TIMEOUT_SEC
        self.canary_binary_overrides: dict[str, str | Path | None] = dict.fromkeys(PROVIDERS)
        self._latest_dual_summary: dict[str, Any] | None = None
        self.codex_dir: Path | None = None
        self.agy_dir: Path | None = None
        self.bridge_json_path = DEFAULT_BRIDGE_JSON_PATH

        # Runtime state
        self._last_exit_ip: str | None = None
        self._last_status: str | None = None
        self._last_full_ip_at: datetime | None = None
        self._last_pow_tier: str | None = None
        self._last_agy_sent_cn: bool = False
        self.bind_host: str = os.environ.get("NETPULSE_BIND_HOST", "127.0.0.1")
        try:
            self.bind_port: int = int(os.environ.get("NETPULSE_BIND_PORT", "8765"))
        except ValueError:
            self.bind_port = 8765
        self.running_flags: dict[str, bool] = {
            "latency": False,
            "speedtest": False,
            "ip": False,
            "dns": False,
            "unlock": False,
            "ai": False,
            "gpt_degrade": False,
            "agy_degrade": False,
            "dual_monitor": False,
            "canary_codex": False,
            "canary_antigravity": False,
            "reset_signals": False,
            "full_audit": False,
        }
        self.last_speed_progress: dict[str, Any] | None = None

    async def start(self) -> None:
        self.config = await self.db.load_config()
        self._last_exit_ip = await self.db.get_last_known_exit_ip()
        self._stop_event.clear()
        self._wake_event.clear()

        self._tasks = [
            asyncio.create_task(self._dual_telemetry_loop(), name="dual_telemetry_loop"),
            asyncio.create_task(self._latency_loop(), name="latency_loop"),
            asyncio.create_task(self._ip_loop(), name="ip_loop"),
            asyncio.create_task(self._dns_loop(), name="dns_loop"),
            asyncio.create_task(self._gpt_degrade_loop(), name="gpt_degrade_loop"),
            asyncio.create_task(self._agy_degrade_loop(), name="agy_degrade_loop"),
            asyncio.create_task(self._speed_loop(), name="speed_loop"),
            asyncio.create_task(self._maintenance_loop(), name="maintenance_loop"),
        ]

    async def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        tasks = [*self._tasks, *self._canary_tasks]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

    async def reload_config(self, new_config: MonitorConfig) -> MonitorConfig:
        self.config = await self.db.save_config(new_config)
        self._wake_event.set()
        self._wake_event.clear()
        await self.broadcast("config_updated", self.config.public_dict())
        return self.config

    # ---------------- SSE Fan-out ----------------

    def subscribe(self) -> asyncio.Queue[str]:
        q: asyncio.Queue[str] = asyncio.Queue(maxsize=100)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[str]) -> None:
        self._subscribers.discard(q)

    async def broadcast(self, event_type: str, payload: Any) -> None:
        msg = f"event: {event_type}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
        dead: list[asyncio.Queue[str]] = []
        for q in self._subscribers:
            try:
                q.put_nowait(msg)
            except asyncio.QueueFull:
                try:
                    q.get_nowait()
                    q.put_nowait(msg)
                except Exception:
                    dead.append(q)
        for q in dead:
            self._subscribers.discard(q)

    def get_status(self) -> dict[str, Any]:
        return {
            "auto_monitor_enabled": self.config.auto_monitor_enabled,
            "background_network_probes_enabled": self.config.background_network_probes_enabled,
            "auto_speedtest_enabled": self.config.auto_speedtest_enabled,
            "running": dict(self.running_flags),
            "last_exit_ip": self._last_exit_ip,
            "last_speed_progress": self.last_speed_progress,
            "subscribers": len(self._subscribers),
        }

    # ---------------- Interruptible Sleep ----------------

    async def _sleep_or_wake(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._wake_event.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    # ---------------- Managed Probe Runners ----------------

    async def execute_latency(self) -> dict[str, Any]:
        async with self._latency_lock:
            self.running_flags["latency"] = True
            await self.broadcast("status", self.get_status())
            try:
                res = await run_latency_round(self.config)
                row_id = await self.db.save_latency_round(res)
                res["id"] = row_id

                # State transition alerts
                cur_status = res["status"]
                if self._last_status is not None and self._last_status != cur_status:
                    if cur_status == "down":
                        await self._record_event("critical", "outage", "节点连通性中断", res["diagnosis"])
                    elif self._last_status == "down" and cur_status in ("healthy", "degraded"):
                        await self._record_event(
                            "info",
                            "outage",
                            "节点已恢复连通",
                            f"当前延迟 {res.get('proxy_avg_ms')} ms，稳定度评分 {res.get('stability_score')}",
                        )
                self._last_status = cur_status

                # Zero-cost IP drift detection from Cloudflare trace
                exit_ip = res.get("exit_ip")
                if exit_ip:
                    await self._handle_exit_ip_observation(exit_ip)

                await self.broadcast("latency_update", res)
                return res
            finally:
                self.running_flags["latency"] = False
                await self.broadcast("status", self.get_status())

    async def execute_ip_quality(self, trigger: str = "manual", target_ip: str | None = None) -> dict[str, Any]:
        async with self._ip_lock:
            self.running_flags["ip"] = True
            await self.broadcast("status", self.get_status())
            try:
                res = await run_ip_quality_check(self.config, trigger=trigger, target_ip=target_ip)
                # Only persist & track IP drift for live proxy exit IP audits (not ad-hoc custom IP lookups)
                if not res.get("custom_target"):
                    row_id = await self.db.save_ip_report(res)
                    res["id"] = row_id
                    self._last_full_ip_at = datetime.now(timezone.utc)

                    if res.get("proxy_ipv4"):
                        if self._last_exit_ip and self._last_exit_ip != res["proxy_ipv4"] and trigger != "ip_change":
                            await self._record_event(
                                "warn",
                                "ip_drift",
                                "检测到出口 IP 漂移",
                                f"出口 IP 从 {self._last_exit_ip} 变更为 {res['proxy_ipv4']}（风控分 {res.get('fraud_risk_score')}/100）",
                                {"old_ip": self._last_exit_ip, "new_ip": res["proxy_ipv4"]},
                            )
                        self._last_exit_ip = res["proxy_ipv4"]

                    if (res.get("dnsbl_listed") or 0) > 0:
                        await self._record_event(
                            "warn",
                            "ip_quality",
                            "IP 命中 DNSBL 黑名单",
                            f"当前出口 IP {res.get('proxy_ipv4')} 命中了 {res['dnsbl_listed']} 个黑名单列表",
                        )

                await self.broadcast("ip_update", res)
                return res
            finally:
                self.running_flags["ip"] = False
                await self.broadcast("status", self.get_status())

    async def execute_dns_leak(self, trigger: str = "manual") -> dict[str, Any]:
        async with self._dns_lock:
            self.running_flags["dns"] = True
            await self.broadcast("status", self.get_status())
            try:
                res = await run_dns_leak_test(self.config, trigger=trigger)
                row_id = await self.db.save_dns_leak(res)
                res["id"] = row_id
                if res.get("leaked"):
                    await self._record_event("critical", "dns_leak", "检测到 DNS 泄露风险", res["summary"])
                await self.broadcast("dns_update", res)
                return res
            finally:
                self.running_flags["dns"] = False
                await self.broadcast("status", self.get_status())

    async def execute_unlock(self) -> dict[str, Any]:
        async with self._unlock_lock:
            self.running_flags["unlock"] = True
            await self.broadcast("status", self.get_status())
            try:
                res = await run_unlock_probe(self.config, exit_ip=self._last_exit_ip)
                row_id = await self.db.save_unlock_report(res)
                res["id"] = row_id
                await self.broadcast("unlock_update", res)
                return res
            finally:
                self.running_flags["unlock"] = False
                await self.broadcast("status", self.get_status())

    async def execute_ai_readiness(self) -> dict[str, Any]:
        async with self._ai_lock:
            self.running_flags["ai"] = True
            await self.broadcast("status", self.get_status())
            try:
                res = await run_ai_readiness_audit(self.config)
                row_id = await self.db.save_ai_report(res)
                res["id"] = row_id
                await self.broadcast("ai_update", res)
                return res
            finally:
                self.running_flags["ai"] = False
                await self.broadcast("status", self.get_status())

    async def execute_gpt_degrade(self, trigger: str = "manual") -> dict[str, Any]:
        async with self._gpt_degrade_lock:
            self.running_flags["gpt_degrade"] = True
            await self.broadcast("status", self.get_status())
            try:
                res = await run_gpt_degrade_check(self.config, trigger=trigger, codex_dir=self.codex_dir)
                row_id = await self.db.save_gpt_degrade_check(res)
                res["id"] = row_id

                cur_tier = res.get("pow_tier")
                if cur_tier == "high_risk" and self._last_pow_tier != "high_risk":
                    await self._record_event(
                        "critical",
                        "gpt_degrade",
                        "检测到 OpenAI PoW 高危降智信号",
                        f"出口 {res.get('exit_ip')} Sentinel 难度骤降至 0x{res.get('pow_difficulty_hex')}（约 {res.get('pow_expected_hashes')} 次哈希）",
                    )
                elif self._last_pow_tier == "high_risk" and cur_tier in ("excellent", "good"):
                    await self._record_event(
                        "info",
                        "gpt_degrade",
                        "OpenAI Sentinel PoW 难度已恢复正常",
                        f"当前难度 0x{res.get('pow_difficulty_hex')}（低降智风险）",
                    )
                if cur_tier:
                    self._last_pow_tier = cur_tier

                await self.broadcast("gpt_degrade_update", res)
                await self.execute_dual_monitor(trigger=trigger)
                return res
            finally:
                self.running_flags["gpt_degrade"] = False
                await self.broadcast("status", self.get_status())

    async def execute_agy_degrade(self, trigger: str = "manual") -> dict[str, Any]:
        async with self._agy_degrade_lock:
            self.running_flags["agy_degrade"] = True
            await self.broadcast("status", self.get_status())
            try:
                res = await run_agy_degrade_check(self.config, trigger=trigger, agy_dir=self.agy_dir)
                row_id = await self.db.save_agy_degrade_check(res)
                res["id"] = row_id

                sent_cn = bool((res.get("google_geo") or {}).get("is_sent_to_cn"))
                if sent_cn and not self._last_agy_sent_cn:
                    await self._record_event(
                        "critical",
                        "agy_degrade",
                        "检测到 Google 归属地疑似送中",
                        f"Google 官方条款归属判定为 {res.get('google_country') or 'China'}，请立即核查节点出口！",
                    )
                self._last_agy_sent_cn = sent_cn

                await self.broadcast("agy_degrade_update", res)
                await self.execute_dual_monitor(trigger=trigger)
                return res
            finally:
                self.running_flags["agy_degrade"] = False
                await self.broadcast("status", self.get_status())

    async def execute_dual_monitor(self, trigger: str = "scheduled", force: bool = False) -> dict[str, Any]:
        async with self._dual_lock:
            return await self._sync_dual_locked(force)

    async def get_reset_signals_cached(self) -> dict[str, Any]:
        cached = await self.db.load_reset_signals_cache()
        if cached and isinstance(cached.get("providers"), dict):
            now = datetime.now(timezone.utc)
            providers = {}
            for pname, report in cached["providers"].items():
                if isinstance(report, dict) and not report.get("reset_time_label") and isinstance(report.get("top_post"), dict):
                    top = report["top_post"]
                    timing = extract_reset_timing(
                        str(top.get("text") or ""), as_utc(top.get("published_at")), now, str(top.get("signal_kind") or ""),
                    )
                    providers[pname] = {**report, **timing}
                else:
                    providers[pname] = report
            return {**cached, "providers": providers, "cached": True}
        return {
            "schema_version": CACHE_SCHEMA_VERSION,
            "checked_at": None,
            "cache_ttl_sec": CACHE_TTL_SEC,
            "cached": True,
            "providers": {
                name: {
                    "provider": name,
                    "label": meta["label"],
                    "lead_name": meta["lead_name"],
                    "handles": list(meta["handles"]),
                    "status": "untested",
                    "tone": "info",
                    "probability_pct": None,
                    "badge": "⚪ 待查询",
                    "headline": f"点击「📡 查重置风向」抓取 @{meta['handles'][0]} 近期公开贴文。",
                    "reset_time_iso": None,
                    "reset_time_label": "点击查询后自动换算北京时间",
                    "timing_kind": "unknown",
                    "reasons": [],
                    "top_post": None,
                    "posts": [],
                    "source": "",
                    "refresh_warning": "",
                    "checked_at": None,
                }
                for name, meta in DEFAULT_PROVIDERS.items()
            },
        }

    async def execute_reset_signals(
        self,
        *,
        provider: str | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        selected = (provider,) if provider in DEFAULT_PROVIDERS else tuple(DEFAULT_PROVIDERS)
        async with self._reset_signals_lock:
            now = datetime.now(timezone.utc)
            cached = await self.db.load_reset_signals_cache()
            if not force and cached and isinstance(cached.get("providers"), dict) and cached.get("schema_version") == CACHE_SCHEMA_VERSION:
                checked = as_utc(cached.get("checked_at"))
                if checked is not None and (now - checked).total_seconds() < CACHE_TTL_SEC:
                    if all(
                        isinstance(cached["providers"].get(p), dict)
                        and cached["providers"][p].get("status") == "ok"
                        for p in selected
                    ):
                        age = max(0, int((now - checked).total_seconds()))
                        return {**cached, "cached": True, "cache_age_sec": age}

            self.running_flags["reset_signals"] = True
            await self.broadcast("status", self.get_status())
            try:
                fresh = await fetch_reset_signals(self.config, providers=selected, now_utc=now)
                merged_providers = dict((cached or {}).get("providers") or {})
                for pname, new_report in fresh["providers"].items():
                    prev_report = merged_providers.get(pname)
                    if (
                        new_report.get("status") != "ok"
                        and isinstance(prev_report, dict)
                        and prev_report.get("status") == "ok"
                    ):
                        merged_providers[pname] = {
                            **prev_report,
                            "refresh_warning": f"本次重抓遇到上游波动（{new_report.get('headline') or '暂不可用'}），已保留上次有效结果。",
                        }
                    else:
                        merged_providers[pname] = {**new_report, "refresh_warning": ""}
                payload = {
                    "schema_version": CACHE_SCHEMA_VERSION,
                    "checked_at": fresh["checked_at"],
                    "cache_ttl_sec": CACHE_TTL_SEC,
                    "cached": False,
                    "providers": merged_providers,
                }
                await self.db.save_reset_signals_cache(payload)
                await self.broadcast("reset_signals_update", payload)
                return payload
            finally:
                self.running_flags["reset_signals"] = False
                await self.broadcast("status", self.get_status())

    async def analyze_reset_signal_text(self, provider: str, text: str, handle: str = "") -> dict[str, Any]:
        async with self._reset_signals_lock:
            now = datetime.now(timezone.utc)
            report = analyze_pasted_post(provider, text, handle=handle, now_utc=now)
            cached = await self.db.load_reset_signals_cache()
            merged_providers = dict((cached or {}).get("providers") or {})
            merged_providers[provider] = report
            payload = {
                "schema_version": CACHE_SCHEMA_VERSION,
                "checked_at": report["checked_at"],
                "cache_ttl_sec": CACHE_TTL_SEC,
                "cached": False,
                "providers": merged_providers,
            }
            await self.db.save_reset_signals_cache(payload)
            await self.broadcast("reset_signals_update", payload)
            return payload

    async def get_canary_status(self) -> dict[str, Any]:
        availability, reservations, *latest = await asyncio.gather(
            asyncio.to_thread(canary_cli_availability, self.canary_binary_overrides), self.db.get_canary_reservations(),
            *(self.db.get_latest_canary_ts(provider) for provider in PROVIDERS),
        )
        now = datetime.now(timezone.utc)
        remaining, running = {}, {}
        for provider, stamp in zip(PROVIDERS, latest):
            reservation = reservations.get(provider)
            lease = as_utc(reservation[1]) if reservation else None
            if reservation and (stamp is None or reservation[0] > stamp):
                stamp = reservation[0]
            remaining[provider] = cooldown_remaining(stamp, now, self.canary_cooldown_sec)
            key = f"canary_{provider}"
            running[key] = self.running_flags[key] or bool(lease and lease > now)
        return {"running": running, "cli_available": availability, "cooldown_remaining_sec": remaining,
                "cli_hints": {provider: CLI_HINTS[provider] for provider in PROVIDERS if not availability[provider]}}

    async def _canary_models(self, providers: tuple[str, ...], model: str | None, effort: str | None) -> dict:
        options = {}
        latest = self._latest_dual_summary or {}
        for provider in providers:
            view = latest.get(provider, {})
            observed = view.get("passive") or {}
            model_seen = model_id(observed.get("model"), "") or model_id(view.get("cognition", {}).get("model"), "")
            effort_seen = effort_id(observed.get("effort") or view.get("cognition", {}).get("effort")).removeprefix("tiered-")
            if provider == "codex":
                directory = self.codex_dir if self.codex_dir is not None else Path.home() / ".codex"
                configured = await asyncio.to_thread(read_codex_config, directory)
                candidate = model or model_seen or configured["configured_model"] or "gpt-6.2-sol"
                chosen = effort or effort_seen or configured["configured_effort"].removeprefix("tiered-")
            else:
                candidate = model or model_seen or "gemini-4-neon"
                suffix = split_agy_model_effort(candidate)[1].removeprefix("tiered-")
                chosen = effort or (suffix if suffix in CANARY_EFFORTS else effort_seen)
            options[provider] = (candidate, chosen if chosen in (*CANARY_EFFORTS, "max") else "xhigh")
        return options

    async def execute_canary_batch(
        self, providers, *, model: str | None = None, effort: str | None = None,
        run_kind: str = "canary", wait: bool = False,
    ) -> dict[str, Any]:
        requested = PROVIDERS if providers == "both" else (providers,) if isinstance(providers, str) else tuple(providers)
        if (not requested or any(provider not in PROVIDERS for provider in requested) or run_kind not in RUN_KINDS
                or (effort is not None and effort not in CANARY_EFFORTS)
                or (model is not None and not (model := model_id(model, "")))):
            raise ValueError("Invalid canary options")
        if self._stop_event.is_set():
            raise CanaryBusyError("Scheduler is closing")
        selected = tuple(provider for provider in PROVIDERS if provider in requested)
        locks = [self._canary_locks[provider] for provider in selected]
        if any(lock.locked() for lock in locks):
            raise CanaryBusyError("Canary run in progress")
        for lock in locks:
            await lock.acquire()
        batch_id = make_event_key("canary_batch", secrets.token_hex(16))
        reserved = False
        try:
            await self.db.reserve_canary_batch(selected, batch_id, self.canary_cooldown_sec, self.canary_timeout_sec + 60)
            reserved = True
            secret, seq = await asyncio.gather(self.db.get_or_create_canary_secret(), self.db.next_canary_seq())
            bundle = await asyncio.to_thread(generate_canary_bundle, secret, seq)
            options = await self._canary_models(selected, model, effort)
            if self._stop_event.is_set():
                raise CanaryBusyError("Scheduler is closing")
        except BaseException:
            try:
                if reserved:
                    await self.db.release_canary_batch(batch_id)
            finally:
                for lock in locks:
                    lock.release()
            raise

        accepted = {"batch_id": batch_id, "run_seq": seq, "instance_id": bundle["instance_id"],
                    "providers": list(selected), "run_kind": run_kind, "status": "accepted"}
        for provider in selected:
            self.running_flags[f"canary_{provider}"] = True
        task = asyncio.create_task(self._run_canary_batch(accepted, bundle, options), name="manual_canary_batch")
        self._canary_tasks.add(task)
        task.add_done_callback(self._canary_finished)
        if wait:
            return {**accepted, "status": "finished", "runs": await task}
        # Let the task enter its cleanup scope before returning acceptance.
        await asyncio.sleep(0)
        return accepted

    def _canary_finished(self, task: asyncio.Task) -> None:
        self._canary_tasks.discard(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.warning("Canary cleanup failed (%s)", type(error).__name__)

    async def _run_canary_batch(self, accepted: dict, bundle: dict, options: dict) -> list[dict]:
        try:
            results = await asyncio.gather(*(
                self._run_canary_provider(provider, accepted, bundle, *choice) for provider, choice in options.items()
            ), return_exceptions=True)
            runs = []
            for result in results:
                if isinstance(result, dict):
                    runs.append(result)
                else:
                    logger.warning("Canary provider failed (%s)", type(result).__name__)
            return runs
        finally:
            try:
                await self.db.release_canary_batch(accepted["batch_id"])
            finally:
                for provider in options:
                    self.running_flags[f"canary_{provider}"] = False
                    self._canary_locks[provider].release()
                await self.broadcast("status", self.get_status())

    async def _run_canary_provider(
        self, provider: str, accepted: dict, bundle: dict, model: str, effort: str,
    ) -> dict:
        batch_id, kind = accepted["batch_id"], accepted["run_kind"]
        row = new_canary_run(provider, model, effort, bundle, batch_id, kind)
        update = {"provider": provider, "batch_id": batch_id, "run_seq": accepted["run_seq"], "run_id": row["run_id"]}
        await self.broadcast("canary_run_update", {**update, "status": "running"})
        try:
            row, event = await execute_canary_run(
                provider, model=model, effort=effort, bundle=bundle, batch_id=batch_id, run_kind=kind,
                budget_usd=self.canary_budget_usd, binary_override=self.canary_binary_overrides[provider],
                timeout_sec=self.canary_timeout_sec, run_id=row["run_id"],
            )
        except asyncio.CancelledError:
            row.update(status="cancelled", error_code="cancelled")
            event = None
        except Exception as exc:
            logger.warning("Canary runner failed (%s)", type(exc).__name__)
            event = None

        async def publish() -> dict:
            async with self._dual_lock:
                revision, _ = await self.db.save_canary_run(row, event)
                try:
                    summary = await self._sync_dual_locked(force=True)
                    revision = summary["revision"]
                except Exception as exc:
                    logger.warning("Canary summary sync failed (%s)", type(exc).__name__)
            await self.broadcast("canary_run_update", {**update, "status": row["status"],
                                                       "run": row, "revision": revision})
            return row

        written = asyncio.create_task(publish())
        try:
            return await asyncio.shield(written)
        except asyncio.CancelledError:
            await written
            raise

    async def _sync_dual_locked(self, force: bool = False) -> dict[str, Any]:
        self.running_flags["dual_monitor"] = True
        try:
            summary, changed = await sync_and_build_summary(
                self.db, codex_dir=self.codex_dir, agy_dir=self.agy_dir,
                bridge_json_path=self.bridge_json_path, force=force,
                canary_binary_overrides=self.canary_binary_overrides, canary_cooldown_sec=self.canary_cooldown_sec,
            )
            self._latest_dual_summary = summary
            if changed or force:
                await self.broadcast("dual_monitor_update", summary)
            return summary
        finally:
            self.running_flags["dual_monitor"] = False

    async def _publish_dual_locked(self, *, bump_revision: bool = True) -> dict[str, Any]:
        summary = await publish_summary_snapshot(
            self.db, codex_dir=self.codex_dir, agy_dir=self.agy_dir,
            bridge_json_path=self.bridge_json_path, bump_revision=bump_revision,
            canary_binary_overrides=self.canary_binary_overrides, canary_cooldown_sec=self.canary_cooldown_sec,
        )
        self._latest_dual_summary = summary
        await self.broadcast("dual_monitor_update", summary)
        return summary

    async def execute_speedtest(self, preset: str | None = None, trigger: str = "manual") -> dict[str, Any]:
        if self._speed_lock.locked():
            return {"busy": True, "message": "已有测速任务正在进行中"}
        async with self._speed_lock:
            self.running_flags["speedtest"] = True
            self.last_speed_progress = {"phase": "starting", "pct": 0, "message": "准备测速..."}
            await self.broadcast("status", self.get_status())

            async def _on_progress(ev: dict[str, Any]) -> None:
                self.last_speed_progress = ev
                await self.broadcast("speedtest_progress", ev)

            try:
                chosen = preset or self.config.speedtest_preset
                res = await run_speed_test(self.config, preset_name=chosen, trigger=trigger, progress_cb=_on_progress)
                row_id = await self.db.save_speed_test(res)
                res["id"] = row_id
                await self.broadcast("speedtest_complete", res)
                return res
            finally:
                self.running_flags["speedtest"] = False
                self.last_speed_progress = None
                await self.broadcast("status", self.get_status())

    async def execute_full_audit(self) -> dict[str, Any]:
        """Run lightweight full health check (latency + IP purity + DNS leak + AI readiness + GPT degrade + unlock) concurrently."""
        self.running_flags["full_audit"] = True
        await self.broadcast("status", self.get_status())
        try:
            latency, ip_rep, dns_rep, unlock_rep, ai_rep, gpt_rep, agy_rep = await asyncio.gather(
                self.execute_latency(),
                self.execute_ip_quality(trigger="manual"),
                self.execute_dns_leak(trigger="manual"),
                self.execute_unlock(),
                self.execute_ai_readiness(),
                self.execute_gpt_degrade(trigger="manual"),
                self.execute_agy_degrade(trigger="manual"),
            )
            payload = {
                "ts": utc_now_iso(),
                "latency": latency,
                "ip": ip_rep,
                "dns": dns_rep,
                "unlock": unlock_rep,
                "ai": ai_rep,
                "gpt_degrade": gpt_rep,
                "agy_degrade": agy_rep,
            }
            await self.broadcast("full_audit_complete", payload)
            return payload
        finally:
            self.running_flags["full_audit"] = False
            await self.broadcast("status", self.get_status())

    async def _handle_exit_ip_observation(self, observed_ip: str) -> None:
        if not self._last_exit_ip:
            self._last_exit_ip = observed_ip
            return
        if observed_ip != self._last_exit_ip:
            old_ip = self._last_exit_ip
            self._last_exit_ip = observed_ip
            await self._record_event(
                "warn",
                "ip_drift",
                "检测到出口 IP 变动",
                f"节点出口 IP 由 {old_ip} 切换为 {observed_ip}，正在自动复测新 IP 纯净度",
                {"old_ip": old_ip, "new_ip": observed_ip},
            )
            asyncio.create_task(self.execute_ip_quality(trigger="ip_change"))

    async def _record_event(
        self,
        severity: str,
        category: str,
        title: str,
        message: str,
        meta: dict[str, Any] | None = None,
    ) -> None:
        ev_id = await self.db.add_event(severity, category, title, message, meta)
        await self.broadcast(
            "event_created",
            {
                "id": ev_id,
                "ts": utc_now_iso(),
                "severity": severity,
                "category": category,
                "title": title,
                "message": message,
                "meta": meta or {},
            },
        )

    # ---------------- Background Loops ----------------

    @property
    def _background_network_enabled(self) -> bool:
        return self.config.auto_monitor_enabled and self.config.background_network_probes_enabled

    async def _latency_loop(self) -> None:
        await asyncio.sleep(2.0)
        while not self._stop_event.is_set():
            if self._background_network_enabled:
                try:
                    await self.execute_latency()
                except Exception:
                    pass
            await self._sleep_or_wake(max(15, self.config.latency_interval_sec))

    async def _ip_loop(self) -> None:
        await asyncio.sleep(4.0)
        while not self._stop_event.is_set():
            if self._background_network_enabled:
                try:
                    need_full = self._last_full_ip_at is None or (
                        datetime.now(timezone.utc) - self._last_full_ip_at > timedelta(hours=6)
                    )
                    if need_full:
                        await self.execute_ip_quality(trigger="scheduled")
                    else:
                        quick = await quick_exit_ip_check(self.config)
                        if quick.get("proxy_ipv4"):
                            await self._handle_exit_ip_observation(quick["proxy_ipv4"])
                except Exception:
                    pass
            await self._sleep_or_wake(max(60, self.config.ip_check_interval_sec))

    async def _dns_loop(self) -> None:
        await asyncio.sleep(6.0)
        while not self._stop_event.is_set():
            if self._background_network_enabled:
                try:
                    await self.execute_dns_leak(trigger="scheduled")
                except Exception:
                    pass
            await self._sleep_or_wake(max(120, self.config.dns_check_interval_sec))

    async def _dual_telemetry_loop(self) -> None:
        await asyncio.sleep(1)
        while not self._stop_event.is_set():
            try:
                await self.execute_dual_monitor()
            except Exception as exc:
                logger.warning("Dual monitor sync failed (%s)", type(exc).__name__)
            await asyncio.sleep(SYNC_INTERVAL_SEC)

    async def _gpt_degrade_loop(self) -> None:
        await asyncio.sleep(8.0)
        while not self._stop_event.is_set():
            if self._background_network_enabled:
                try:
                    await self.execute_gpt_degrade(trigger="scheduled")
                except Exception:
                    pass
            await self._sleep_or_wake(max(120, self.config.gpt_degrade_interval_sec))

    async def _agy_degrade_loop(self) -> None:
        await asyncio.sleep(3.0)
        while not self._stop_event.is_set():
            if self._background_network_enabled:
                try:
                    await self.execute_agy_degrade(trigger="scheduled")
                except Exception:
                    pass
            await self._sleep_or_wake(max(120, self.config.agy_degrade_interval_sec))

    async def _speed_loop(self) -> None:
        # Never run bandwidth-consuming speedtest immediately on startup
        while not self._stop_event.is_set():
            interval_sec = max(1800, self.config.speedtest_interval_min * 60)
            await self._sleep_or_wake(interval_sec)
            if self._stop_event.is_set():
                break
            if self._background_network_enabled and self.config.auto_speedtest_enabled:
                try:
                    await self.execute_speedtest(
                        preset=self.config.scheduled_speedtest_preset,
                        trigger="scheduled",
                    )
                except Exception:
                    pass

    async def _maintenance_loop(self) -> None:
        while not self._stop_event.is_set():
            await self._sleep_or_wake(3600 * 6)
            if self._stop_event.is_set():
                break
            try:
                await self.db.prune_old_records(self.config.retention_days)
            except Exception:
                pass
