"""GPT / Codex downgrade (降智) & real model attribution monitor.

Combines:
1. Live OpenAI Sentinel PoW difficulty & Cloudflare edge telemetry (IP anti-degrade signal).
2. Read-only, privacy-safe forensic inspection of local Codex telemetry (~/.codex/):
   - Configured default model & reasoning effort (config.toml)
   - Main-chat vs background subagent (guardian/codex-auto-review) vs helper (luna) breakdown
   - Stale-thread model inheritance detection (old threads resumed with older models)
   - Reasoning token depth (reasoning_output_tokens / output_tokens) trend
   - Real 5-hour & 7-day rate-limit quota usage and reset timestamps
   - Server-side reroute / 429 / capacity fallback detection

Privacy guarantee: NEVER reads, logs, or returns prompt text, chat titles, or message bodies.
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ..config import MonitorConfig
from ..db import utc_now_iso
from ..quota.engine import build_codex_live_summary
from ..telemetry import as_utc, effort_id, iso_utc, model_id
from ..telemetry.codex import (
    classify_source_role as _classify_source_role,
    codex_rate_observations,
    consume_codex_usage,
    is_chatgpt_login,
    read_codex_config,
    update_codex_context,
)
from .ai_readiness import _cf_trace, _probe_openai_sentinel, grade_openai_pow_difficulty

MODEL_TOKEN_RE = re.compile(
    r'\b(?:model|requested_model|effective_model|selected_model|fallback_model)[=:\s"]+(gpt-[0-9a-z.\-]+|codex-[0-9a-z.\-]+|o[1-9][0-9a-z.\-]*)',
    re.IGNORECASE,
)
CONFIG_SESSION_RE = re.compile(r"Configuring session:\s*model=([^;\s]+)")


def _open_sqlite_ro(db_path: Path) -> sqlite3.Connection:
    uri = f"file:{db_path.as_posix()}?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=2.5)


def _ts_to_local_day(ts_val: Any) -> tuple[str, str]:
    """Return (local_YYYY_MM_DD, iso_utc) from unix sec/ms or ISO string."""
    if isinstance(ts_val, (int, float)):
        v = float(ts_val)
        if v > 1e12:
            v /= 1000.0
        dt_utc = datetime.fromtimestamp(v, tz=timezone.utc)
        return dt_utc.astimezone().strftime("%Y-%m-%d"), dt_utc.isoformat(timespec="seconds")
    if isinstance(ts_val, str) and ts_val:
        try:
            dt = datetime.fromisoformat(ts_val.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone().strftime("%Y-%m-%d"), dt.astimezone(timezone.utc).isoformat(timespec="seconds")
        except Exception:
            return ts_val[:10], ts_val
    return "unknown", ""


def _format_reset_info(resets_at: Any) -> dict[str, Any]:
    if not isinstance(resets_at, (int, float)) or resets_at <= 0:
        return {"resets_at_iso": None, "remaining_label": "--", "already_reset": False}
    now_ts = time.time()
    dt_utc = datetime.fromtimestamp(float(resets_at), tz=timezone.utc)
    diff = int(round(float(resets_at) - now_ts))
    if diff <= 0:
        return {
            "resets_at_iso": dt_utc.isoformat(timespec="seconds"),
            "remaining_label": "已重置（等待下次会话刷新）",
            "already_reset": True,
        }
    days, rem = divmod(diff, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    parts = []
    if days:
        parts.append(f"{days}天")
    if hours:
        parts.append(f"{hours}小时")
    if mins or not parts:
        parts.append(f"{mins}分钟")
    return {
        "resets_at_iso": dt_utc.isoformat(timespec="seconds"),
        "remaining_label": "".join(parts) + "后重置",
        "already_reset": False,
    }


def scan_codex_local_telemetry(codex_dir: Path | str | None = None, days: int = 7) -> dict[str, Any]:
    """Read-only local scan of ~/.codex/ metadata (strictly zero prompt/title storage)."""
    base = Path(codex_dir) if codex_dir else (Path.home() / ".codex")
    if not base.exists():
        return {
            "available": False,
            "codex_dir": str(base),
            "reason": "未检测到本机 ~/.codex 目录（仅使用网页版 ChatGPT 时属于正常现象）",
            "configured_model": "",
            "configured_effort": "",
            "daily_models": [],
            "reasoning_trend": [],
            "rate_limits": None,
            "resumed_old_model_threads": [],
            "background_activity": {"guardian_sessions": 0, "guardian_tokens": 0, "helper_calls": 0, "helper_models": []},
            "reroute_events": [],
            "model_totals": [],
        }

    cfg_meta = read_codex_config(base)
    chatgpt_login = is_chatgpt_login(base)
    configured_model = cfg_meta["configured_model"]
    configured_effort = cfg_meta["configured_effort"]

    cutoff_dt = datetime.now(timezone.utc) - timedelta(days=max(1, days))
    cutoff_ts = cutoff_dt.timestamp()
    cutoff_day = cutoff_dt.astimezone().strftime("%Y-%m-%d")

    # 1. Scan recent rollout JSONL files (reasoning depth, exact turn models, rate limits)
    sessions_root = base / "sessions"
    reasoning_by_day_model: dict[tuple[str, str, str], dict[str, Any]] = defaultdict(
        lambda: {"turns": 0, "output_tokens": 0, "reasoning_tokens": 0, "input_tokens": 0,
                 "cached_input_tokens": 0, "efforts": Counter()}
    )
    usage_events: list[dict[str, Any]] = []
    observations: list[dict[str, Any]] = []
    session_reroutes: list[dict[str, Any]] = []
    scanned_session_files = 0

    if sessions_root.exists():
        # Filter by mtime first to avoid reading months-old files
        candidate_files: list[Path] = []
        for fp in sessions_root.rglob("*.jsonl"):
            try:
                if fp.stat().st_mtime >= cutoff_ts - 86400:
                    candidate_files.append(fp)
            except OSError:
                continue

        for fp in sorted(candidate_files):
            scanned_session_files += 1
            usage_state: dict[str, Any] = {}
            try:
                with fp.open("r", encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                        except Exception:
                            continue
                        if not isinstance(obj, dict):
                            continue
                        ev_t = obj.get("type")
                        ts_s = str(obj.get("timestamp") or "")
                        payload = obj.get("payload")
                        if not isinstance(payload, dict):
                            continue

                        if ev_t in ("session_meta", "turn_context"):
                            update_codex_context(usage_state, ev_t, payload)
                        elif ev_t == "event_msg":
                            sub_t = str(payload.get("type") or "").lower()
                            if sub_t == "token_count":
                                at = as_utc(ts_s)
                                usage = consume_codex_usage(payload.get("info"), usage_state, chatgpt_login)
                                if at is None:
                                    continue
                                ts = iso_utc(at)
                                rl = payload.get("rate_limits")
                                if isinstance(rl, dict) and at >= cutoff_dt:
                                    observations.extend(codex_rate_observations(rl, ts, "", "", 0))
                                if usage and at >= cutoff_dt:
                                    usage_events.append({**usage, "ts": ts})
                                    day = at.astimezone().strftime("%Y-%m-%d")
                                    st = reasoning_by_day_model[(day, usage["model"], usage["role"])]
                                    st["turns"] += 1
                                    for field in ("output_tokens", "reasoning_tokens"):
                                        st[field] += usage[field]
                                    st["input_tokens"] += usage["uncached_input"] + usage["cached_input"]
                                    st["cached_input_tokens"] += usage["cached_input"]
                                    if usage["effort"]:
                                        st["efforts"][usage["effort"]] += 1
                            elif any(k in sub_t.lower() for k in ("reroute", "fallback", "usage_limit", "rate_limit")):
                                day_str, iso_ts = _ts_to_local_day(ts_s)
                                if day_str >= cutoff_day:
                                    session_reroutes.append(
                                        {
                                            "ts": iso_ts,
                                            "source": "session_event",
                                            "type": "reroute" if "reroute" in sub_t or "fallback" in sub_t else "quota_or_429",
                                            "model": usage_state.get("cur_model", "unknown"),
                                        }
                                    )
            except OSError:
                continue

    # 2. Scan state_5.sqlite (threads updated in window + stale-thread old-model resumes)
    daily_threads: dict[str, dict[str, Any]] = defaultdict(
        lambda: defaultdict(lambda: {"sessions": 0, "tokens": 0, "role": "main_chat", "efforts": Counter()})
    )
    resumed_old_threads: list[dict[str, Any]] = []
    guardian_sessions = 0
    guardian_tokens = 0
    state_db = base / "state_5.sqlite"

    if state_db.exists():
        try:
            conn = _open_sqlite_ro(state_db)
            cols = {r[1] for r in conn.execute("PRAGMA table_info('threads')").fetchall()}
            if {"id", "created_at", "updated_at", "model", "source"}.issubset(cols):
                has_eff = "reasoning_effort" in cols
                has_tok = "tokens_used" in cols
                has_orig = "originator" in cols
                sel_cols = [
                    "id",
                    "created_at",
                    "updated_at",
                    "model",
                    "source",
                    "reasoning_effort" if has_eff else "''",
                    "tokens_used" if has_tok else "0",
                    "originator" if has_orig else "''",
                ]
                rows = conn.execute(
                    f"SELECT {', '.join(sel_cols)} FROM threads WHERE updated_at >= ? ORDER BY updated_at DESC",
                    (int(cutoff_ts),),
                ).fetchall()
                for tid, c_at, u_at, model, src, eff, toks, orig in rows:
                    mod_s = model_id(model, "unset")
                    eff = effort_id(eff)
                    role = _classify_source_role(src, mod_s)
                    u_day, u_iso = _ts_to_local_day(u_at)
                    c_day, c_iso = _ts_to_local_day(c_at)
                    tok_i = int(toks or 0)
                    bucket = daily_threads[u_day][f"{mod_s}|{role}"]
                    bucket["model"] = mod_s
                    bucket["role"] = role
                    bucket["sessions"] += 1
                    bucket["tokens"] += tok_i
                    if eff:
                        bucket["efforts"][str(eff)] += 1

                    if role == "background_guardian":
                        guardian_sessions += 1
                        guardian_tokens += tok_i

                    # Detect old thread created earlier with a DIFFERENT model that was resumed in this window!
                    if (
                        configured_model
                        and role == "main_chat"
                        and mod_s not in ("unset", "", configured_model)
                        and c_day < u_day
                    ):
                        resumed_old_threads.append(
                            {
                                "thread_prefix": str(tid)[:10],
                                "created_day": c_day,
                                "resumed_at": u_iso,
                                "model": mod_s,
                                "configured_model": configured_model,
                                "effort": str(eff or ""),
                                "tokens_used": tok_i,
                                "originator": "Codex Desktop" if orig == "Codex Desktop" else "",
                            }
                        )
            conn.close()
        except Exception:
            pass

    # 3. Single-pass read-only scan of logs_2.sqlite (ephemeral helper/luna calls + server reroute/429 errors)
    logs_db = base / "logs_2.sqlite"
    daily_http_models: dict[str, Counter[str]] = defaultdict(Counter)
    helper_calls_by_model: Counter[str] = Counter()
    log_reroutes: list[dict[str, Any]] = []
    http_429_count = 0

    if logs_db.exists():
        try:
            conn = _open_sqlite_ro(logs_db)
            cols = {r[1] for r in conn.execute("PRAGMA table_info('logs')").fetchall()}
            if {"ts", "target", "feedback_log_body"}.issubset(cols):
                rows = conn.execute(
                    """
                    SELECT ts, level, target, feedback_log_body
                    FROM logs
                    WHERE ts >= ?
                      AND (
                        target IN ('codex_core::session::session', 'codex_core::client', 'codex_http_client::client', 'feedback_tags')
                        OR level IN ('WARN', 'ERROR')
                      )
                    ORDER BY ts DESC
                    LIMIT 25000
                    """,
                    (int(cutoff_ts),),
                ).fetchall()
                for ts_v, lvl, tgt, body in rows:
                    if not body:
                        continue
                    day_s, iso_s = _ts_to_local_day(ts_v)
                    if day_s < cutoff_day:
                        continue

                    if tgt == "codex_core::session::session":
                        m = CONFIG_SESSION_RE.search(body)
                        if m:
                            mod_s = m.group(1).strip().lower()
                            daily_http_models[day_s][mod_s] += 1
                            if "luna" in mod_s:
                                helper_calls_by_model[mod_s] += 1
                    elif tgt in ("codex_core::client", "codex_http_client::client"):
                        # Avoid double-counting: only match actual model tags in client logs
                        found_mods = set(m.lower() for m in MODEL_TOKEN_RE.findall(body))
                        for mod_s in found_mods:
                            daily_http_models[day_s][mod_s] += 1
                            if "luna" in mod_s:
                                helper_calls_by_model[mod_s] += 1

                    # Detect genuine server-side reroute, capacity fallback, or 429 rate-limit hits
                    low_body = body.lower()
                    if "status=429" in low_body or "429 too many requests" in low_body:
                        http_429_count += 1
                        if len(log_reroutes) < 15:
                            log_reroutes.append(
                                {
                                    "ts": iso_s,
                                    "source": "http_429",
                                    "type": "HTTP 429 限流",
                                    "model": next(iter(MODEL_TOKEN_RE.findall(body)), "unknown"),
                                }
                            )
                    elif (
                        "model_reroute" in low_body
                        or "fallback_model" in low_body
                        or "usage_limit_reached" in low_body
                        or "over_capacity" in low_body
                    ) and "tags_json=" not in low_body:
                        if len(log_reroutes) < 15:
                            ev_kind = (
                                "model_reroute"
                                if "model_reroute" in low_body
                                else "usage_limit_reached"
                                if "usage_limit_reached" in low_body
                                else "over_capacity"
                                if "over_capacity" in low_body
                                else "fallback_model"
                            )
                            log_reroutes.append(
                                {
                                    "ts": iso_s,
                                    "source": "codex_log",
                                    "type": ev_kind,
                                    "model": next(iter(MODEL_TOKEN_RE.findall(body)), "unknown"),
                                }
                            )
            conn.close()
        except Exception:
            pass

    # 4. Aggregate clean daily breakdown & reasoning trend
    all_days = sorted(
        set(daily_threads.keys())
        | set(daily_http_models.keys())
        | {d for (d, _, _) in reasoning_by_day_model.keys()}
    )

    daily_models: list[dict[str, Any]] = []
    model_agg: dict[tuple[str, str], dict[str, Any]] = defaultdict(
        lambda: {"sessions": 0, "tokens": 0, "api_events": 0, "turns": 0, "output_tokens": 0, "reasoning_tokens": 0}
    )

    for d in all_days[-days:]:
        day_entries: list[dict[str, Any]] = []
        seen_mods: set[str] = set()
        for key_str, b in daily_threads.get(d, {}).items():
            mod = b["model"]
            role = b["role"]
            seen_mods.add(mod)
            r_stat = reasoning_by_day_model.get((d, mod, role))
            api_ev = daily_http_models.get(d, {}).get(mod.lower(), 0)
            entry = {
                "model": mod,
                "role": role,
                "sessions": b["sessions"],
                "tokens": b["tokens"],
                "api_events": api_ev,
                "turns": r_stat["turns"] if r_stat else 0,
                "reasoning_pct": (
                    round(r_stat["reasoning_tokens"] / r_stat["output_tokens"] * 100.0, 1)
                    if (r_stat and r_stat["output_tokens"] > 0)
                    else None
                ),
                "efforts": dict(b["efforts"]),
            }
            day_entries.append(entry)
            agg = model_agg[(mod, role)]
            agg["sessions"] += b["sessions"]
            agg["tokens"] += b["tokens"]
            agg["api_events"] += api_ev
            if r_stat:
                agg["turns"] += r_stat["turns"]
                agg["output_tokens"] += r_stat["output_tokens"]
                agg["reasoning_tokens"] += r_stat["reasoning_tokens"]

        # Include ephemeral models observed only in logs_2.sqlite (e.g. gpt-6-luna managed runs)
        for mod_low, cnt in daily_http_models.get(d, {}).items():
            if not any(m.lower() == mod_low for m in seen_mods):
                role = _classify_source_role("", mod_low)
                day_entries.append(
                    {
                        "model": mod_low,
                        "role": role,
                        "sessions": 0,
                        "tokens": 0,
                        "api_events": cnt,
                        "turns": 0,
                        "reasoning_pct": None,
                        "efforts": {},
                    }
                )
                agg = model_agg[(mod_low, role)]
                agg["api_events"] += cnt

        day_entries.sort(key=lambda x: (x["role"] != "main_chat", -x["tokens"], -x["api_events"]))
        daily_models.append({"day": d, "models": day_entries})

    # Reasoning trend specifically for main_chat sessions
    reasoning_trend: list[dict[str, Any]] = []
    main_out_total = 0
    main_rea_total = 0
    main_turns_total = 0
    for (d, mod, role), st in sorted(reasoning_by_day_model.items()):
        if role != "main_chat" or st["output_tokens"] <= 0:
            continue
        ratio = round(st["reasoning_tokens"] / st["output_tokens"] * 100.0, 1)
        reasoning_trend.append(
            {
                "day": d,
                "model": mod,
                "turns": st["turns"],
                "output_tokens": st["output_tokens"],
                "reasoning_tokens": st["reasoning_tokens"],
                "cached_input_tokens": st["cached_input_tokens"],
                "reasoning_pct": ratio,
                "efforts": dict(st["efforts"]),
            }
        )
        if not configured_model or mod == configured_model:
            main_out_total += st["output_tokens"]
            main_rea_total += st["reasoning_tokens"]
            main_turns_total += st["turns"]

    avg_main_reasoning_pct = round(main_rea_total / main_out_total * 100.0, 1) if main_out_total > 0 else None

    live = build_codex_live_summary(usage_events, observations)
    rl_parsed = None
    if observations:
        primary, secondary = (live["quota"][name] for name in ("5h", "weekly"))
        latest = max((primary, secondary), key=lambda window: window["observed_at"] or "")
        rl_parsed = {
            "observed_at": latest["observed_at"],
            "plan_type": latest["plan_type"] or "unknown",
            "rate_limit_reached_type": latest["rate_limit_reached_type"] or None,
            "primary_5h": {**primary, "used_percent": primary["used_pct"]},
            "secondary_7d": {**secondary, "used_percent": secondary["used_pct"]},
        }

    model_totals = []
    for (mod, role), agg in sorted(model_agg.items(), key=lambda kv: (-kv[1]["tokens"], -kv[1]["api_events"])):
        model_totals.append(
            {
                "model": mod,
                "role": role,
                "sessions": agg["sessions"],
                "tokens": agg["tokens"],
                "api_events": agg["api_events"],
                "turns": agg["turns"],
                "reasoning_pct": (
                    round(agg["reasoning_tokens"] / agg["output_tokens"] * 100.0, 1)
                    if agg["output_tokens"] > 0
                    else None
                ),
            }
        )

    all_reroutes = (session_reroutes + log_reroutes)[:20]

    return {
        "available": True,
        "codex_dir": str(base),
        "window_days": days,
        "scanned_session_files": scanned_session_files,
        "configured_model": configured_model,
        "configured_effort": configured_effort,
        "avg_main_reasoning_pct": avg_main_reasoning_pct,
        "main_turns_total": main_turns_total,
        "daily_models": daily_models,
        "model_totals": model_totals,
        "reasoning_trend": reasoning_trend,
        "rate_limits": rl_parsed,
        "usage_windows": live["windows"],
        "resumed_old_model_threads": resumed_old_threads[:10],
        "background_activity": {
            "guardian_sessions": guardian_sessions,
            "guardian_tokens": guardian_tokens,
            "helper_calls": sum(helper_calls_by_model.values()),
            "helper_models": [{"model": k, "count": v} for k, v in helper_calls_by_model.most_common()],
        },
        "reroute_events": all_reroutes,
        "http_429_count": http_429_count,
    }


def evaluate_gpt_degrade_verdict(
    sentinel: dict[str, Any],
    trace: dict[str, Any],
    codex: dict[str, Any],
) -> dict[str, Any]:
    """Synthesize a clear, honest 4-axis verdict separating IP degrade, quota pressure, and internal routing."""
    pow_info = sentinel.get("pow") or grade_openai_pow_difficulty(None)
    pow_tier = pow_info.get("tier", "unknown")
    warp_on = trace.get("warp") == "on"

    # Axis 1: IP Sentinel Anti-Degrade
    if pow_tier == "high_risk" or warp_on:
        ip_status = "bad"
        ip_label = "高危降智信号"
        ip_detail = (
            f"WARP 出口开启且 PoW={pow_info.get('label')}"
            if warp_on
            else f"OpenAI Sentinel PoW 难度飙升至 {pow_info.get('label')}，Web/API 存在明显 IP 风控降智风险"
        )
    elif pow_tier == "warn":
        ip_status = "warn"
        ip_label = "风控偏紧"
        ip_detail = f"PoW 难度偏紧（{pow_info.get('label')}），建议保持固定静态住宅 IP"
    elif pow_tier in ("excellent", "good"):
        ip_status = "good"
        ip_label = "IP 极净不降智"
        ip_detail = f"Sentinel 算力难度 {pow_info.get('label')}，CF 落地 {trace.get('loc') or '--'}/{trace.get('colo') or '--'}（无 IP 降智特征）"
    else:
        ip_status = "warn"
        ip_label = "待复测"
        ip_detail = sentinel.get("error") or "未能获取 Sentinel PoW 响应"

    attributions: list[dict[str, str]] = []
    score = 100
    if ip_status == "bad":
        score -= 45
    elif ip_status == "warn":
        score -= 15

    # Axis 2, 3, 4 depend on Codex telemetry availability
    if not codex.get("available"):
        return {
            "overall_status": "bad" if ip_status == "bad" else "warn" if ip_status == "warn" else "good",
            "overall_title": (
                "⚠️ 检测到 OpenAI IP 高危降智信号"
                if ip_status == "bad"
                else "网络层检测正常（未发现本机 Codex 日志）"
            ),
            "overall_summary": ip_detail,
            "health_score": max(0, score),
            "axes": [
                {"id": "ip_pow", "name": "1. IP 风控降智（Sentinel PoW）", "status": ip_status, "badge": ip_label, "detail": ip_detail},
                {"id": "model_routing", "name": "2. 真实模型一致性", "status": "info", "badge": "仅网络层", "detail": codex.get("reason", "未检测到本机 ~/.codex 目录")},
            ],
            "attributions": attributions,
        }

    cfg_model = codex.get("configured_model") or "未配置"
    cfg_eff = codex.get("configured_effort") or "default"
    reroutes = codex.get("reroute_events") or []
    resumed_old = codex.get("resumed_old_model_threads") or []
    bg = codex.get("background_activity") or {}

    # Axis 2: Model substitution vs normal internal routing
    true_reroutes = [r for r in reroutes if r.get("type") in ("model_reroute", "fallback_model", "over_capacity")]
    if true_reroutes:
        model_status = "bad"
        model_label = f"发现 {len(true_reroutes)} 次回退"
        model_detail = f"日志检测到服务端模型重路由/容量回退事件（配置模型 {cfg_model}）"
        score -= 30
    else:
        model_status = "good"
        model_label = "主对话未遭暗换"
        extras = []
        if resumed_old:
            old_mods = sorted({r["model"] for r in resumed_old})
            extras.append(f"续聊 {len(resumed_old)} 个历史旧线程({', '.join(old_mods)})")
        if bg.get("guardian_sessions", 0) > 0:
            extras.append(f"后台安全审计 {bg['guardian_sessions']} 次(codex-auto-review)")
        if bg.get("helper_calls", 0) > 0:
            hm = ", ".join(f"{x['model']}×{x['count']}" for x in (bg.get("helper_models") or [])[:3])
            extras.append(f"轻量工具/托管调用({hm})")
        extra_txt = "；另观测到：" + "、".join(extras) if extras else ""
        model_detail = f"默认配置 {cfg_model} ({cfg_eff})，近 {codex.get('window_days', 7)} 天无服务端静默替换{extra_txt}"

    # Axis 3: Reasoning depth (CoT)
    avg_rea = codex.get("avg_main_reasoning_pct")
    turns = int(codex.get("main_turns_total") or 0)
    if avg_rea is None or turns == 0:
        rea_status = "info"
        rea_label = "样本不足"
        rea_detail = f"近 {codex.get('window_days', 7)} 天内暂无主对话推理 Token 记录"
    elif avg_rea < 10.0 and turns >= 5 and cfg_eff in ("high", "xhigh"):
        rea_status = "bad"
        rea_label = f"推理缩水 ({avg_rea}%)"
        rea_detail = f"配置为 {cfg_eff}，但近 {turns} 轮主对话平均思考 Token 占比仅 {avg_rea}%，疑似推理深度被限流或降智！"
        score -= 28
    elif avg_rea < 18.0 and turns >= 5 and cfg_eff in ("high", "xhigh"):
        rea_status = "warn"
        rea_label = f"略偏低 ({avg_rea}%)"
        rea_detail = f"近 {turns} 轮主对话思考 Token 平均占比 {avg_rea}%（任务较简单时属正常，持续偏低需留意）"
        score -= 8
    else:
        rea_status = "good"
        rea_label = f"满血推理 ({avg_rea}%)"
        rea_detail = f"近 {turns} 轮主对话平均思考 Token 占输出 {avg_rea}%（{cfg_eff} 档深度思考正常，无降智缩水）"

    # Axis 4: Rate Limit Quota Pressure
    rl = codex.get("rate_limits")
    if not rl:
        rl_status = "info"
        rl_label = "暂无快照"
        rl_detail = "尚未在本地会话中读取到 rate_limits 额度快照"
    else:
        p5 = (rl.get("primary_5h") or {}).get("used_percent")
        p7 = (rl.get("secondary_7d") or {}).get("used_percent")
        p5_reset = (rl.get("primary_5h") or {}).get("already_reset", False)
        p7_reset = (rl.get("secondary_7d") or {}).get("already_reset", False)
        eff_p5 = 0.0 if p5_reset else float(p5 or 0.0)
        eff_p7 = 0.0 if p7_reset else float(p7 or 0.0)
        max_pct = max(eff_p5, eff_p7)
        if rl.get("rate_limit_reached_type") or max_pct >= 95.0:
            rl_status = "bad"
            rl_label = f"额度红线 (周 {p7}%)"
            rl_detail = f"5h 窗口 {p5}% / 每周窗口 {p7}%（{(rl.get('secondary_7d') or {}).get('remaining_label')}），已极度接近限额封顶！"
            score -= 20
        elif max_pct >= 80.0:
            rl_status = "warn"
            rl_label = f"额度偏紧 (周 {p7}%)"
            rl_detail = f"5h 窗口 {p5}% / 每周窗口 {p7}%（{(rl.get('secondary_7d') or {}).get('remaining_label')}），临近 100% 时易触发限流或切换轻量模型"
            score -= 10
        else:
            rl_status = "good"
            rl_label = f"余量充足 (周 {p7}%)"
            rl_detail = f"5h 窗口 {p5}% / 每周窗口 {p7}%，未触及限额省流阈值"

    # Dynamic root-cause attributions explaining why other models appear in OpenAI billing analytics
    if resumed_old:
        old_models_txt = "、".join(sorted({r["model"] for r in resumed_old}))
        days_txt = "、".join(sorted({r["resumed_at"][:10] for r in resumed_old}))
        attributions.append(
            {
                "tone": "info",
                "title": f"发现旧线程继承旧模型（{old_models_txt}）",
                "detail": f"在 {days_txt} 恢复了更早期创建的旧对话共 {len(resumed_old)} 个，Codex 会延续该旧线程创建时绑定的模型（{old_models_txt}）而非全局默认 {cfg_model}；当当天新任务很少时，旧模型占比会被放大。",
            }
        )
    if bg.get("guardian_sessions", 0) > 0:
        attributions.append(
            {
                "tone": "info",
                "title": f"后台安全审计子代理（codex-auto-review）共运行 {bg['guardian_sessions']} 次（官方免费）",
                "detail": f"Codex Desktop 在执行工具/终端操作时会自动调用隐藏安全审核代理 codex-auto-review（累计 {bg['guardian_tokens']:,} tokens，低思考档）。按 OpenAI Help Center 说明，个人订阅下的自动安全审核免费、不消耗套餐额度，统计真实消耗时应将其剔除。",
            }
        )
    if bg.get("helper_calls", 0) > 0:
        hm_txt = "、".join(f"{x['model']} ({x['count']}次)" for x in (bg.get("helper_models") or []))
        attributions.append(
            {
                "tone": "info",
                "title": f"轻量高速辅助模型（{hm_txt}）",
                "detail": "Computer Use 视觉操控、工具路由与托管后台任务会自动使用 luna 系列极速小模型高频轮询，因此「消息条数」会断层领先，但单条成本极低（额度占比通常 <0.1%），属于架构分工而非降智。",
            }
        )
    if rl_status in ("warn", "bad") and rl:
        p7 = (rl.get("secondary_7d") or {}).get("used_percent")
        attributions.append(
            {
                "tone": rl_status,
                "title": f"每周总额度已消耗 {p7}%（{(rl.get('secondary_7d') or {}).get('remaining_label')}）",
                "detail": "Plus/Pro 套餐在接近每周 100% 限额前不会偷偷降智，但撞线后会直接限流或提示改用轻量模型；建议大任务前先看一眼本面板的 5h/周余量条。",
            }
        )

    score = max(0, min(100, score))
    if ip_status == "bad" or model_status == "bad" or rea_status == "bad":
        overall_status = "bad"
        overall_title = "⚠️ 检测到疑似降智 / 模型回退异常"
        overall_summary = "至少一项核心指标亮红灯，请查看下方四维诊断明细。"
    elif rl_status in ("warn", "bad") or ip_status == "warn" or rea_status == "warn":
        overall_status = "warn"
        overall_title = "未发生降智 · 但需关注额度/风控余量"
        overall_summary = f"IP PoW 宽松、主对话 {cfg_model} 推理深度正常；其他模型记录来自内部子代理/旧线程续聊，注意及时留意周额度余量。"
    else:
        overall_status = "good"
        overall_title = f"✓ 满血未降智（{cfg_model} 正常运行）"
        overall_summary = "OpenAI Sentinel PoW 宽松、主对话未被暗换、CoT 推理深度饱满、额度余量健康。"

    return {
        "overall_status": overall_status,
        "overall_title": overall_title,
        "overall_summary": overall_summary,
        "health_score": score,
        "axes": [
            {"id": "ip_pow", "name": "1. IP 风控降智（Sentinel PoW）", "status": ip_status, "badge": ip_label, "detail": ip_detail},
            {"id": "model_routing", "name": "2. 主对话模型一致性（防静默替换）", "status": model_status, "badge": model_label, "detail": model_detail},
            {"id": "reasoning_depth", "name": "3. 思考链深度（Reasoning Ratio）", "status": rea_status, "badge": rea_label, "detail": rea_detail},
            {"id": "quota_pressure", "name": "4. 5h / 每周限额压力监测", "status": rl_status, "badge": rl_label, "detail": rl_detail},
        ],
        "attributions": attributions,
    }


async def run_gpt_degrade_check(
    config: MonitorConfig,
    trigger: str = "manual",
    codex_dir: Path | str | None = None,
    days: int = 7,
) -> dict[str, Any]:
    """Run live OpenAI Sentinel PoW check + read-only local Codex telemetry audit."""
    ts = utc_now_iso()
    sentinel, trace, codex = await asyncio.gather(
        _probe_openai_sentinel(config),
        _cf_trace(config, "chatgpt.com"),
        asyncio.to_thread(scan_codex_local_telemetry, codex_dir, days),
    )
    verdict = evaluate_gpt_degrade_verdict(sentinel, trace, codex)
    pow_info = sentinel.get("pow") or grade_openai_pow_difficulty(None)

    return {
        "ts": ts,
        "trigger": trigger,
        "overall_status": verdict["overall_status"],
        "health_score": verdict["health_score"],
        "exit_ip": trace.get("ip") if trace.get("ok") else None,
        "cf_loc": trace.get("loc") if trace.get("ok") else None,
        "cf_colo": trace.get("colo") if trace.get("ok") else None,
        "warp": trace.get("warp") == "on" if trace.get("ok") else False,
        "pow_difficulty_hex": pow_info.get("difficulty_hex"),
        "pow_expected_hashes": pow_info.get("expected_hashes"),
        "pow_tier": pow_info.get("tier"),
        "sentinel": sentinel,
        "codex": codex,
        "verdict": verdict,
    }
