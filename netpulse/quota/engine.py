"""Project live quota from native observations and the local token ledger."""

import json
import math
import os
import random
import re
import subprocess
import threading
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import median
from typing import Any, Callable

from ..cognition.runners import _command_prefix, find_agy_binary, find_codex_binary
from ..telemetry import as_utc, iso_utc, number
from ..telemetry.tail import make_event_key
from .pricing import is_agy_gemini_pool_model

WINDOW_MINUTES = {"5h": 300, "weekly": 10080}
_WINDOW_TEXT = re.compile(r"(?:^|\s)(5\s*(?:h|hours?|小时)|five\s+hour|7\s*(?:d|days?|天)|weekly|每周|周额度|周池)(?=\s|[:：]|$)", re.I)
_PCT = r"(?P<pct>-?\d+(?:\.\d+)?)\s*[%％]"
_LABEL = r"(?P<label>remaining|left|used|剩余|还剩|已用|已使用|消耗)"
_WATERLINE = re.compile(rf"{_LABEL}\s*[:：]?\s*{_PCT}|{_PCT.replace('pct', 'pct_after')}\s*{_LABEL.replace('label', 'label_after')}", re.I)
_DURATION = re.compile(r"(\d+)\s*(天|小时|分钟|分|days?|hours?|mins?(?:utes?)?|d|h|m)(?![a-zA-Z])", re.I)
_RESET = re.compile(r"resets?\s*(?:in|:|：)|(?:后)?(?:重置|刷新|恢复|回血)", re.I)
_ISO_TS = re.compile(r"\b(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2}))\b")
_EPOCH_FLOOR = datetime(1970, 1, 2, tzinfo=timezone.utc)
_CODEX_PLANS = frozenset({
    "free", "go", "plus", "pro", "pro_100", "pro_200", "pro_500", "team",
    "business", "enterprise", "edu", "api", "unknown",
})
_CODEX_REACHED = frozenset({
    "primary", "secondary", "primary_limit", "secondary_limit", "credits",
    "individual_limit", "spend_control", "rate_limit", "usage_limit",
})


def _parse_agy_tsv_rows(raw_text: str, now: datetime) -> list[dict[str, Any]]:
    """Parse tab-separated rows produced by `agy -p /usage`."""
    gemini_rows: list[dict[str, Any]] = []
    other_rows: list[dict[str, Any]] = []
    for raw_line in raw_text.splitlines():
        parts = [part.strip() for part in raw_line.split("\t") if part.strip()]
        if len(parts) < 3:
            continue
        group_name, limit_name, pct_text = parts[0], parts[1], parts[2]
        low_limit = limit_name.lower()
        if "five hour" in low_limit or "5h" in low_limit or "5 hour" in low_limit:
            window = "5h"
        elif "weekly" in low_limit or "7d" in low_limit or "week" in low_limit:
            window = "weekly"
        else:
            continue
        pct_match = re.search(r"(-?\d+(?:\.\d+)?)\s*[%％]", pct_text)
        if pct_match is None:
            continue
        pct = float(pct_match.group(1))
        if not 0.0 <= pct <= 100.0:
            continue
        remaining = 100.0 - pct if "used" in low_limit else pct
        minutes: float | None = None
        if len(parts) >= 4:
            reset_dt = as_utc(parts[3])
            if reset_dt is not None and reset_dt > _EPOCH_FLOOR:
                delta_min = (reset_dt - now).total_seconds() / 60.0
                if delta_min >= -1.0:
                    minutes = round(min(float(WINDOW_MINUTES[window]), max(0.0, delta_min)), 2)
        entry = {
            "window_type": window, "remaining_pct": remaining,
            "used_pct": 100.0 - remaining, "minutes_to_reset": minutes,
        }
        if "gemini" in group_name.lower():
            gemini_rows.append(entry)
        else:
            other_rows.append(entry)
    selected = gemini_rows or other_rows
    deduped: dict[str, dict[str, Any]] = {}
    for row in selected:
        deduped[row["window_type"]] = row
    return [deduped[key] for key in ("5h", "weekly") if key in deduped]


def parse_agy_usage_all(
    raw_text: str, default_window: str = "5h", *, now_utc: datetime | None = None,
) -> list[dict[str, Any]]:
    now = now_utc or datetime.now(timezone.utc)
    tsv_rows = _parse_agy_tsv_rows(raw_text, now)
    if tsv_rows:
        return tsv_rows
    candidates: list[dict[str, Any]] = []
    window = default_window if default_window in WINDOW_MINUTES else "5h"
    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        header = _WINDOW_TEXT.search(line)
        if header and not _RESET.search(line[:header.start()]):
            label = header.group(1).lower()
            window = "5h" if label.startswith(("5", "five")) else "weekly"
        match = _WATERLINE.search(line)
        if match is None:
            continue
        pct = float(match.group("pct") or match.group("pct_after"))
        if not 0 <= pct <= 100:
            continue
        label = (match.group("label") or match.group("label_after")).lower()
        remaining = 100.0 - pct if label in {"used", "已用", "已使用", "消耗"} else pct
        duration: float | int | None = None
        suffix = line[match.end():]
        if _RESET.search(suffix):
            parts = _DURATION.findall(suffix)
            if parts:
                duration = sum(int(count) * _duration_multiplier(unit) for count, unit in parts)
                if duration > WINDOW_MINUTES[window]:
                    continue
        elif iso_match := _ISO_TS.search(suffix):
            reset_dt = as_utc(iso_match.group(1))
            if reset_dt is not None and reset_dt > _EPOCH_FLOOR:
                delta_min = (reset_dt - now).total_seconds() / 60.0
                if delta_min >= -1.0:
                    duration = round(min(float(WINDOW_MINUTES[window]), max(0.0, delta_min)), 2)
        candidates.append({"window_type": window, "remaining_pct": remaining,
                           "used_pct": 100.0 - remaining, "minutes_to_reset": duration})
    return candidates


def parse_agy_usage_text(
    raw_text: str, default_window: str = "5h", *, now_utc: datetime | None = None,
) -> dict[str, Any] | None:
    candidates = parse_agy_usage_all(raw_text, default_window, now_utc=now_utc)
    return next((row for row in candidates if row["window_type"] == default_window),
                candidates[0] if candidates else None)


def _duration_multiplier(unit: str) -> int:
    if unit.lower().startswith("d") or unit == "天":
        return 1440
    if unit.lower().startswith("h") or unit == "小时":
        return 60
    return 1


def _read_agy_cli_usage(
    agy_bin: str | Path | None = None, *, default_window: str = "5h", timeout_sec: float = 15.0,
) -> dict[str, Any] | None:
    binary = find_agy_binary(agy_bin)
    if binary is None:
        return None
    command = [*_command_prefix(binary), "-p", "/usage", "--print-timeout", f"{max(5, int(timeout_sec))}s"]
    try:
        proc = subprocess.run(
            command, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout_sec + 3.0, check=False,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    now = datetime.now(timezone.utc)
    rows = parse_agy_usage_all(proc.stdout, default_window, now_utc=now)
    if not rows:
        return None
    observed_iso = iso_utc(now)
    bucket = int(now.timestamp()) // 5
    readings = [
        {**row, "observed_at_iso": observed_iso,
         "idempotency_key": make_event_key("agy_cli_usage", row["window_type"], row["remaining_pct"],
                                           row["minutes_to_reset"], bucket)}
        for row in rows
    ]
    primary = next((row for row in readings if row["window_type"] == default_window), readings[0])
    return {**primary, "supported": True, "fallback_required": False, "source": "agy_cli_usage", "readings": readings}


def try_read_local_agy_usage(
    agy_dir: Path | None = None, *, default_window: str = "5h", agy_bin: str | Path | None = None,
) -> dict[str, Any]:
    base = Path(agy_dir) if agy_dir is not None else Path.home() / ".gemini" / "antigravity"
    path = base / "usage.txt"
    try:
        before = path.stat()
        with path.open("rb") as stream:
            content = stream.read(65_537)
        after = path.stat()
        if len(content) <= 65_536 and (before.st_mtime_ns, before.st_size) == (after.st_mtime_ns, after.st_size):
            observed = datetime.fromtimestamp(after.st_mtime, timezone.utc)
            reading = parse_agy_usage_text(content.decode("utf-8-sig"), default_window, now_utc=observed)
            if reading is not None:
                minutes = reading["minutes_to_reset"]
                expires = observed + timedelta(minutes=minutes if minutes is not None
                                               else WINDOW_MINUTES[reading["window_type"]])
                if observed <= datetime.now(timezone.utc) < expires:
                    key = make_event_key("agy_usage_file", after.st_mtime_ns, reading)
                    return {**reading, "supported": True, "fallback_required": False,
                            "observed_at_iso": iso_utc(observed), "idempotency_key": key}
    except (OSError, ValueError, OverflowError):
        reading = None
    if agy_bin is not None or agy_dir is None:
        cli_result = _read_agy_cli_usage(agy_bin, default_window=default_window)
        if cli_result is not None:
            return cli_result
    return _agy_usage_fallback()


def _codex_app_server_observations(result: dict[str, Any], now: datetime) -> list[dict[str, Any]]:
    pools: list[dict[str, Any]] = []
    by_id = result.get("rateLimitsByLimitId")
    if isinstance(by_id, dict) and by_id:
        pools.extend(item for item in by_id.values() if isinstance(item, dict))
    elif isinstance(result.get("rateLimits"), dict):
        pools.append(result["rateLimits"])
    observed_iso = iso_utc(now)
    bucket = int(now.timestamp()) // 5
    observations: list[dict[str, Any]] = []
    for pool in pools:
        limit_id = str(pool.get("limitId") or pool.get("limit_id") or "codex").strip()[:64] or "codex"
        raw_plan = str(pool.get("planType") or pool.get("plan_type") or "").strip().lower()
        plan = raw_plan if raw_plan in _CODEX_PLANS else ""
        raw_reached = str(pool.get("rateLimitReachedType") or pool.get("rate_limit_reached_type") or "").strip().lower()
        reached = raw_reached if raw_reached in _CODEX_REACHED else ""
        credits = pool.get("credits") if isinstance(pool.get("credits"), dict) else {}
        meta: dict[str, Any] = {}
        if isinstance(credits.get("hasCredits", credits.get("has_credits")), bool):
            meta["has_credits"] = credits.get("hasCredits", credits.get("has_credits"))
        if isinstance(credits.get("unlimited"), bool):
            meta["unlimited"] = credits["unlimited"]
        bal = number(credits.get("balance"))
        if bal is not None:
            meta["credit_balance"] = bal
        for field, default_window in (("primary", "5h"), ("secondary", "weekly")):
            slot = pool.get(field)
            if not isinstance(slot, dict):
                continue
            used = number(slot.get("usedPercent", slot.get("used_percent")))
            if used is None or not 0.0 <= used <= 100.0:
                continue
            mins_raw = number(slot.get("windowDurationMins", slot.get("window_minutes")))
            window_minutes = int(round(mins_raw)) if mins_raw and mins_raw > 0 else WINDOW_MINUTES[default_window]
            window_type = "weekly" if window_minutes >= 1440 else "5h"
            reset_raw = slot.get("resetsAt", slot.get("resets_at"))
            reset_dt = (datetime.fromtimestamp(float(reset_raw), timezone.utc)
                        if number(reset_raw) is not None and float(reset_raw) > 0 else as_utc(reset_raw))
            resets_iso = iso_utc(reset_dt) if reset_dt is not None else None
            observations.append({
                "idempotency_key": make_event_key("codex_app_server", limit_id, window_type, used, resets_iso, bucket),
                "provider": "codex", "window_type": window_type, "limit_id": limit_id,
                "window_minutes": window_minutes, "observed_at": observed_iso, "resets_at": resets_iso,
                "used_pct": float(used), "remaining_pct": max(0.0, 100.0 - float(used)),
                "source": "codex_app_server", "plan_type": plan, "rate_limit_reached_type": reached, "meta": meta,
            })
    return observations


def read_live_codex_rate_limits(
    codex_bin: str | Path | None = None, *, timeout_sec: float = 12.0,
) -> dict[str, Any]:
    """Query live Codex cloud rate limits via official `codex app-server` (zero model calls)."""
    binary = find_codex_binary(codex_bin)
    if binary is None:
        return {"supported": False, "observations": [], "reason": "未找到 Codex CLI，无法同步云端实时水位。"}
    command = [*_command_prefix(binary), "app-server"]
    wire = "\n".join(json.dumps(msg, separators=(",", ":")) for msg in (
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"clientInfo": {"name": "netpulse-quota", "version": "1.0"}}},
        {"jsonrpc": "2.0", "method": "initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "account/rateLimits/read", "params": {}},
    )) + "\n"
    proc: subprocess.Popen[str] | None = None
    result_payload: dict[str, Any] | None = None

    def _read_until_reply(stream, holder: list[dict[str, Any]]) -> None:
        for _ in range(64):
            line = stream.readline()
            if not line:
                break
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(row, dict) and row.get("id") == 2 and isinstance(row.get("result"), dict):
                holder.append(row["result"])
                break

    try:
        proc = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(wire)
        proc.stdin.flush()
        holder: list[dict[str, Any]] = []
        reader = threading.Thread(target=_read_until_reply, args=(proc.stdout, holder), daemon=True)
        reader.start()
        reader.join(timeout=timeout_sec)
        if holder:
            result_payload = holder[0]
    except (OSError, ValueError):
        return {"supported": False, "observations": [], "reason": "Codex 实时额度查询不可用。"}
    finally:
        if proc is not None:
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except OSError:
                    result_payload = result_payload
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
    if result_payload is None:
        return {"supported": False, "observations": [], "reason": "Codex 实时额度查询超时或未返回有效读数。"}
    now = datetime.now(timezone.utc)
    observations = _codex_app_server_observations(result_payload, now)
    if not observations:
        return {"supported": False, "observations": [], "reason": "Codex 返回中不包含有效额度窗口。"}
    return {"supported": True, "observations": observations, "observed_at": iso_utc(now)}


def _agy_usage_fallback() -> dict[str, Any]:
    return {"supported": False, "fallback_required": True, "reason": "填入云端剩余百分比，或粘贴 /usage 读数。"}


def agy_anchor_reset(anchor: dict[str, Any], at: datetime) -> datetime | None:
    reset = as_utc(anchor.get("resets_at"))
    if reset:
        return reset
    minutes = number(anchor.get("minutes_to_reset"))
    if minutes is not None and 0 <= minutes <= WINDOW_MINUTES.get(anchor.get("window_type"), 300):
        return at + timedelta(minutes=minutes)
    return None


def reset_label(reset: datetime | None, now: datetime) -> str:
    if reset is None:
        return "重置时间待同步"
    seconds = (reset - now).total_seconds()
    if seconds <= 0:
        return "等待下一窗口读数"
    minutes = math.ceil(seconds / 60)
    days, remainder = divmod(minutes, 1440)
    hours, mins = divmod(remainder, 60)
    parts = [f"{value}{unit}" for value, unit in ((days, "天"), (hours, "小时"), (mins, "分钟")) if value]
    return "".join(parts) + "后重置"


def _timed_usage(usage_events: list[dict], provider: str, now: datetime) -> list[tuple[datetime, dict]]:
    result = []
    for event in usage_events:
        if event.get("provider") != provider:
            continue
        at = as_utc(event.get("ts"))
        if at and at <= now:
            result.append((at, event))
    return result


def summarize_usage(rows: list[dict]) -> dict[str, Any]:
    billable = [row for row in rows if row.get("is_billable", True)]
    free_reviews = [row for row in rows if not row.get("is_billable", True)]
    totals = {
        name: sum(row.get(name, 0) for row in billable)
        for name in ("uncached_input", "cached_input", "output_tokens", "reasoning_tokens")
    }
    money = {name: math.fsum(row.get(name, 0.0) for row in billable)
             for name in ("api_usd", "codex_credits", "cache_saved_usd")}
    input_total = totals["uncached_input"] + totals["cached_input"]
    return {
        **totals, **money, "turns": len(billable),
        "cache_hit_pct": 100.0 * totals["cached_input"] / input_total if input_total else None,
        "free_review_turns": len(free_reviews),
        "free_review_tokens": sum(row.get("uncached_input", 0) + row.get("cached_input", 0)
                                  + row.get("output_tokens", 0) for row in free_reviews),
        "unpriced_turns": sum(row.get("meta", {}).get("pricing_known") is False for row in billable),
    }


def compute_agy_live_quota(
    window_type: str,
    snapshots: list[dict],
    usage_events: list[dict],
    analysis: dict,
    full_pool_override: float | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    now = now_utc or datetime.now(timezone.utc)
    window_minutes = WINDOW_MINUTES[window_type]
    window_span = timedelta(minutes=window_minutes)
    anchors = []
    for snap in snapshots:
        if snap.get("window_type", "5h") != window_type:
            continue
        at = as_utc(snap.get("ts") or snap.get("observed_at"))
        remaining = number(snap.get("remaining_pct"))
        if at and at <= now and remaining is not None and 0 <= remaining <= 100:
            anchors.append((at, snap.get("id", 0), remaining, snap))
    status = {
        "window_type": window_type, "window_minutes": window_minutes, "anchor_at": None,
        "estimated_used_pct": None, "estimated_remaining_pct": None,
        "estimated_used_usd": None, "estimated_remaining_usd": None,
        "full_pool_usd": None, "post_anchor_usd": 0.0, "estimated_turns_left": None,
        "median_turn_usd": None, "resets_at_iso": None,
        "reset_countdown_label": reset_label(None, now), "already_reset": False,
        "source": "uncalibrated", "confidence": "missing",
    }
    turns = _timed_usage(usage_events, "antigravity", now)
    turns = [
        (at, row) for at, row in turns
        if row.get("is_billable", True) and is_agy_gemini_pool_model(row.get("base_model") or row.get("model"))
    ]
    if anchors:
        anchor_at, _, remaining, anchor = max(anchors, key=lambda row: (row[0], row[1]))
        reset = agy_anchor_reset(anchor, anchor_at)
        cutoff = min(now, reset) if reset else now
        window_start = as_utc(anchor.get("window_start_ts")) or anchor_at - window_span
        post_anchor = math.fsum(row.get("api_usd", 0.0) for at, row in turns if anchor_at < at <= cutoff)
        stale = now >= (reset or anchor_at + window_span)
        status.update(
            anchor_at=iso_utc(anchor_at), anchor_used_pct=100.0 - remaining,
            post_anchor_usd=post_anchor, resets_at_iso=iso_utc(reset) if reset else None,
            reset_countdown_label=reset_label(reset, now),
            already_reset=bool(reset and now >= reset),
            source="local_plus_cloud_anchor" if post_anchor > 0 else "cloud_anchor",
            confidence="stale" if stale else "estimated" if post_anchor else "observed",
            estimated_used_pct=100.0 - remaining, estimated_remaining_pct=remaining,
        )
    else:
        anchor = {}
        window_start, cutoff = now - window_span, now

    status["window_usage"] = summarize_usage([row for at, row in turns if window_start <= at <= cutoff])
    pool_key = "avg_5h_full_usd" if window_type == "5h" else "avg_weekly_full_usd"
    candidates = (full_pool_override, analysis.get("summary", {}).get(pool_key), anchor.get("implied_full_usd"))
    pool = next((p for value in candidates if (p := number(value)) is not None and p > 0), None)
    status["full_pool_usd"] = pool
    if not anchor:
        return status
    if pool is None:
        if status["confidence"] != "stale":
            status["confidence"] = "anchor_only"
        return status

    estimated_usd = pool * (status["anchor_used_pct"] / 100.0) + status["post_anchor_usd"]
    used = min(100.0, max(0.0, status["anchor_used_pct"] + 100.0 * status["post_anchor_usd"] / pool))
    remaining_usd = max(0.0, pool - estimated_usd)
    main = [row for _, row in sorted(turns, key=lambda item: item[0], reverse=True)
            if row.get("role") == "main_chat"]
    current = (main[0].get("base_model"), main[0].get("effort")) if main else None
    matched = [row for row in main if (row.get("base_model"), row.get("effort")) == current]
    recent = (matched if len(matched) >= 3 else main)[:20]
    median_cost = median(row.get("api_usd", 0.0) for row in recent) if recent else None
    status.update(estimated_used_usd=estimated_usd, estimated_used_pct=used,
                  estimated_remaining_pct=100.0 - used, estimated_remaining_usd=remaining_usd,
                  median_turn_usd=median_cost,
                  estimated_turns_left=math.floor(math.nextafter(remaining_usd / median_cost, math.inf))
                  if median_cost and median_cost > 0 else None)
    return status


def build_codex_live_summary(
    usage_events: list[dict], quota_observations: list[dict], now_utc: datetime | None = None
) -> dict[str, Any]:
    now = now_utc or datetime.now(timezone.utc)
    turns = _timed_usage(usage_events, "codex", now)
    windows = {"all": summarize_usage([row for _, row in turns])}
    for name, elapsed in (("5h", 5), ("24h", 24), ("7d", 168)):
        start = now - timedelta(hours=elapsed)
        windows[name] = summarize_usage([row for at, row in turns if at >= start])

    spend = _billable_spend(turns)
    pools = analyze_codex_cycles(quota_observations, spend, now)

    quota = {}
    for name, minutes in WINDOW_MINUTES.items():
        candidates = [pool for (_, window), pool in pools.items() if window == name]
        pool = max(candidates, key=lambda item: (item.limit_id == "codex", item.observation_count,
                                                 item.active[-1].at, item.limit_id), default=None)
        obs = pool.active[-1].reading if pool else {}
        used = number(obs.get("used_pct"))
        reset = as_utc(obs.get("resets_at"))
        stale = bool(reset and now >= reset)
        cycles = pool.calibrated if pool else []
        estimate = cycles[-1] if cycles else {}
        quota[name] = {
            "window_type": name, "window_minutes": minutes, "used_pct": used,
            "remaining_pct": max(0.0, 100.0 - used) if used is not None else None,
            "resets_at_iso": iso_utc(reset) if reset else None, "remaining_label": reset_label(reset, now),
            "already_reset": stale, "observed_at": obs.get("observed_at"),
            "plan_type": obs.get("plan_type", ""), "rate_limit_reached_type": obs.get("rate_limit_reached_type", ""),
            "source": (obs.get("source") if obs.get("source") in ("codex_rate_limits", "codex_app_server")
                       else "codex_rate_limits") if obs else "unobserved",
            "confidence": "stale" if stale else "observed" if obs else "missing",
            "credits": obs.get("meta", {}),
            "usd_per_pct": estimate.get("usd_per_pct"),
            "implied_full_usd": estimate.get("implied_full_usd"),
            "calibration_source": ("active_cycle" if pool and estimate.get("cycle_key") == pool.active_key
                                   else "historical_cycle" if estimate else "unmeasured"),
            "calibrated_cycles": cycles,
            **compute_codex_burn_and_eta(pool.active if pool and not pool.paid else [], spend, now),
            "shrinkage": evaluate_codex_shrinkage(cycles, name),
        }
    return {"windows": windows, "quota": quota}


@dataclass(frozen=True)
class _Cutpoint:
    at: datetime
    used: float
    reset: datetime | None
    reading: dict
    has_credits: bool | None
    balance: float | None
    reached_credits: bool


@dataclass
class _PoolCycles:
    limit_id: str
    observation_count: int
    active: list[_Cutpoint]
    active_key: str
    paid: bool
    calibrated: list[dict]


_Spend = Callable[[datetime, datetime], float]


def _billable_spend(turns: list[tuple[datetime, dict]]) -> _Spend:
    entries = sorted(
        (at, amount) for at, row in turns
        if row.get("is_billable", True) and (amount := number(row.get("api_usd"))) is not None and amount > 0
    )
    times = [at for at, _ in entries]
    amounts = [amount for _, amount in entries]

    def spend(start: datetime, end: datetime) -> float:
        return math.fsum(amounts[bisect_right(times, start):bisect_right(times, end)])

    return spend


def _reset_changed(left: datetime | None, right: datetime | None) -> bool:
    if left is None or right is None:
        return left != right
    return abs((left - right).total_seconds()) > 120


def analyze_codex_cycles(
    quota_observations: list[dict], spend: _Spend, now: datetime,
) -> dict[tuple[str, str], _PoolCycles]:
    by_pool: dict[tuple[str, str], dict[datetime, _Cutpoint]] = defaultdict(dict)
    for row in quota_observations:
        window = row.get("window_type")
        if row.get("provider") != "codex" or window not in WINDOW_MINUTES:
            continue
        at = as_utc(row.get("observed_at"))
        used = number(row.get("used_pct"))
        if at is None or at > now or used is None or not 0 <= used <= 100:
            continue
        limit = row.get("limit_id") or "codex"
        credits = row.get("meta") or {}
        flag = credits.get("has_credits")
        by_pool[limit, window][at] = _Cutpoint(
            at, used, as_utc(row.get("resets_at")), row, flag if isinstance(flag, bool) else None,
            number(credits.get("credit_balance")), row.get("rate_limit_reached_type") == "credits",
        )

    results = {}
    for (limit, window), cutpoints in by_pool.items():
        points = sorted(cutpoints.values(), key=lambda point: point.at)
        display_step = next(step for step in (1.0, 0.5, 0.1)
                            if step == 0.1 or all(abs(point.used / step - round(point.used / step)) < 1e-6
                                                  for point in points))
        min_delta = max(10.0, 5.0 * display_step)
        active, calibrated = [], []
        paid = False
        for point in points:
            if active:
                previous = active[-1]
                minutes = number(point.reading.get("window_minutes")) or WINDOW_MINUTES[window]
                reset = _reset_changed(previous.reset, point.reset)
                if previous.reset and previous.at < previous.reset <= point.at:
                    reset = True
                balance_drop = (previous.balance is not None and point.balance is not None
                                and point.balance < previous.balance - 1e-6)
                credit_change = previous.has_credits != point.has_credits
                takeover = balance_drop or point.reached_credits or (credit_change and point.has_credits is True)
                if (reset or point.used < previous.used - 1e-6 or (point.at - previous.at).total_seconds() > minutes * 60
                        or credit_change or (takeover and not paid)):
                    if not paid and (entry := _calibrate_codex_cycle(active, limit, window, spend, min_delta)):
                        calibrated.append(entry)
                    active = []
                    paid = point.reached_credits if reset else takeover or (paid and point.has_credits is not False)
            else:
                paid = point.reached_credits
            active.append(point)
        if not paid and (entry := _calibrate_codex_cycle(active, limit, window, spend, min_delta)):
            calibrated.append(entry)
        results[limit, window] = _PoolCycles(limit, len(points), active, _codex_cycle_key(limit, window, active),
                                           paid, calibrated)
    return results


def _codex_cycle_key(limit: str, window: str, points: list[_Cutpoint]) -> str:
    return make_event_key("codex_cycle", limit, window, iso_utc(points[0].at))


def _calibrate_codex_cycle(
    points: list[_Cutpoint], limit: str, window: str, spend: _Spend, min_delta: float,
) -> dict | None:
    """Keep the widest uninterrupted measurement in each partition."""
    if len(points) < 2:
        return None
    stretches: list[list[tuple[_Cutpoint, _Cutpoint, float, float]]] = [[]]
    anchor = points[0]
    for right in points[1:]:
        delta = right.used - anchor.used
        if delta <= 0:
            continue
        cost = spend(anchor.at, right.at)
        if delta >= 1.0 and cost == 0.0:
            if stretches[-1]:
                stretches.append([])
            anchor = right
            continue
        stretches[-1].append((anchor, right, delta, cost))
        anchor = right
    best = None
    for segments in stretches:
        delta = math.fsum(segment[2] for segment in segments)
        if delta < min_delta:
            continue
        measured = math.fsum(segment[3] for segment in segments)
        if measured > 0 and (best is None or delta >= best["delta_pct"]):
            start, finish = segments[0][0], segments[-1][1]
            best = {
                "cycle_key": _codex_cycle_key(limit, window, points), "limit_id": limit, "window_type": window,
                "start_ts": iso_utc(start.at), "end_ts": iso_utc(finish.at),
                "resets_at": iso_utc(finish.reset) if finish.reset else None, "delta_pct": delta,
                "measured_usd": measured, "usd_per_pct": measured / delta,
                "implied_full_usd": 100.0 * measured / delta,
            }
    return best


def compute_codex_burn_and_eta(points: list[_Cutpoint], spend: _Spend, now: datetime) -> dict[str, Any]:
    result = dict(burn_pct_per_hour=None, burn_usd_per_hour=None, eta_minutes=None,
                  eta_label="燃速采样中", will_exhaust_before_reset=None)
    if not points:
        return result
    latest = points[-1]
    hour = timedelta(hours=1)
    if now - latest.at > hour or (latest.reset and latest.reset <= now):
        return result
    trailing = [point for point in points if now - hour <= point.at <= now]
    if len(trailing) < 3 or trailing[-1].at - trailing[0].at < timedelta(minutes=15):
        trailing = [point for point in points if latest.at - hour <= point.at <= latest.at]
    if len(trailing) < 3:
        return result
    first, last = trailing[0], trailing[-1]
    hours = (last.at - first.at).total_seconds() / 3600.0
    if hours < 0.25 or last.used <= first.used:
        return result
    burn = (last.used - first.used) / hours
    eta = max(0.0, 100.0 - latest.used) / burn * 60.0
    can_exhaust = latest.reset is None or eta * 60.0 <= (latest.reset - now).total_seconds()
    hh, mm = divmod(math.ceil(eta), 60)
    duration = f"{hh}小时{mm}分" if hh else f"{mm}分钟"
    result.update(
        burn_pct_per_hour=burn, burn_usd_per_hour=spend(first.at, last.at) / hours,
        eta_minutes=eta, will_exhaust_before_reset=can_exhaust,
        eta_label=f"按当前燃速约 {duration}耗尽" if can_exhaust else "本窗口内充裕（重置前不会耗尽）",
    )
    return result


def evaluate_codex_shrinkage(cycles: list[dict], window_type: str) -> dict[str, Any]:
    by_limit = defaultdict(list)
    for entry in cycles:
        if entry["window_type"] == window_type and entry["implied_full_usd"] > 0:
            by_limit[entry["limit_id"]].append(entry)
    comparable = max(by_limit.values(), key=lambda rows: (
        rows[0]["limit_id"] == "codex", len(rows), rows[0]["limit_id"],
    ), default=[])
    # Rollbacks or missing logs can split one reset into multiple calibrated fragments.
    distinct, reset_cycles = [], []
    for entry in comparable:
        reset = as_utc(entry.get("resets_at"))
        if reset is None:
            distinct.append(entry)
        else:
            reset_cycles.append((reset, entry))
    reset_cycles.sort(key=lambda pair: pair[0])
    group_reset = None
    for reset, entry in reset_cycles:
        if group_reset is None or _reset_changed(group_reset, reset):
            distinct.append(entry)
            group_reset = reset
        elif (entry["delta_pct"], entry["end_ts"]) > (distinct[-1]["delta_pct"], distinct[-1]["end_ts"]):
            distinct[-1] = entry
    amounts = [entry["implied_full_usd"] for entry in sorted(distinct, key=lambda row: row["end_ts"])]
    n = len(amounts)
    result = {
        "status": "collecting", "tone": "info", "baseline_cycles": max(0, n - 3), "recent_cycles": min(3, n),
        "needed_cycles": 11, "total_cycles": n, "baseline_usd": median(amounts) if n else None, "recent_usd": None,
        "change_pct": None, "ratio_upper_95": None, "label": f"防暗砍基线积累中 ({n}/11 周期)",
        "detail": "以同一额度池的 8 个历史周期和最近 3 个可比周期交叉复核。",
    }
    if n < 11:
        return result

    baseline, recent = amounts[:-3], amounts[-3:]
    base_med, recent_med = median(baseline), median(recent)
    change = (recent_med - base_med) / base_med * 100.0
    rng = random.Random(20261201)
    trials = 1000
    ratios = []
    for _ in range(trials):
        b_sample = rng.choices(baseline, k=len(baseline))
        r_sample = rng.choices(recent, k=len(recent))
        ratios.append(median(r_sample) / median(b_sample))
    upper = sorted(ratios)[int(0.95 * (trials - 1))]
    if change <= -15.0 and upper < 0.90:
        status, tone, label = "shrunk", "bad", "有效额度折算下降"
    elif change >= 15.0:
        status, tone, label = "expanded", "good", "额度池放宽"
    else:
        status, tone, label = "stable", "good", "含金量稳定"
    return {
        **result, "status": status, "tone": tone, "label": label,
        "baseline_usd": base_med, "recent_usd": recent_med, "change_pct": change, "ratio_upper_95": upper,
        "detail": f"折算满额从 {base_med:.2f} 美元到 {recent_med:.2f} 美元（{change:+.1f}%），"
                  f"重采样比值 95% 上界 {upper:.3f}。",
    }
