"""Antigravity (反重力) downgrade (降智), real served model, official API USD ledger & quota calibrator.

Combines:
1. Live Google official geolocation & CAPTCHA check (policies.google.com/terms, YouTube GL, Gemini unlock).
2. Read-only, privacy-safe forensic scan of local Antigravity transcripts
   (~/.gemini/antigravity/brain/*/.system_generated/logs/transcript.jsonl):
   - Exact served model & thinking tier per turn (e.g. gemini-4-neon-xhigh vs medium, subagent hydrogen/flash)
   - Mid-conversation thinking-tier drop detection (e.g. xhigh -> medium after app update or silent fallback)
   - Thinking (CoT) firing rate, average thinking length, and output depth
   - Official Nov 2026 API USD equivalent ledger across 5h / 24h / 7d / All-Time windows
     (uncached input + prompt cache read + output/thinking + cache savings + cold-rebill USD waste)
   - Cold cache-miss re-bill detector (cache_read_tokens == 0 with >= 50K uncached input tokens)
   - Active heavy-context conversation warning (> 180K tokens, recommending /compact)
   - Cloud quota % snapshot calibrator: converts user-entered remaining % (+ optional minutes to refill)
     into exact implied 5h / weekly full-quota dollar value ($/1% and $ for 100%)

Privacy guarantee: NEVER reads, logs, stores, or returns user prompts, assistant prose, thinking text, or chat titles.
"""

from __future__ import annotations

import asyncio
import json
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ..config import MonitorConfig
from ..db import utc_now_iso
from ..quota.engine import agy_anchor_reset
from ..quota.pricing import compute_agy_turn_usd as compute_turn_usd
from ..quota.pricing import get_agy_pricing_catalog, get_model_api_rates, is_agy_gemini_pool_model
from ..telemetry import iso_utc, model_id, token_count
from ..telemetry.agy import UUID_RE, classify_agy_error, split_agy_model_effort
from .ai_readiness import _probe_google_official_geo

EFFORT_RANK = {
    "xhigh": 4,
    "tiered-xhigh": 4,
    "high": 3,
    "tiered-high": 3,
    "medium": 2,
    "tiered-medium": 2,
    "low": 1,
    "tiered-low": 1,
    "minimal": 0,
}

def _parse_iso_dt(ts_str: Any) -> datetime | None:
    if not isinstance(ts_str, str) or not ts_str:
        return None
    try:
        dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _empty_window_stats() -> dict[str, Any]:
    return {
        "turns": 0,
        "uncached_input": 0,
        "cache_read": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "cache_hit_pct": None,
        "weighted_burn_m": 0.0,
        "api_usd": 0.0,
        "usd_uncached_in": 0.0,
        "usd_cache_read": 0.0,
        "usd_output": 0.0,
        "cache_saved_usd": 0.0,
        "cold_rebill_count": 0,
        "cold_rebill_tokens": 0,
        "cold_rebill_usd": 0.0,
    }


def _add_turn_to_window(
    w_obj: dict[str, Any],
    in_t: int,
    cr_t: int,
    out_t: int,
    u_in: float,
    u_cr: float,
    u_out: float,
    u_saved: float,
    is_cold_rebill: bool,
) -> None:
    w_obj["turns"] += 1
    w_obj["uncached_input"] += in_t
    w_obj["cache_read"] += cr_t
    w_obj["output_tokens"] += out_t
    w_obj["usd_uncached_in"] += u_in
    w_obj["usd_cache_read"] += u_cr
    w_obj["usd_output"] += u_out
    w_obj["cache_saved_usd"] += u_saved
    if is_cold_rebill:
        w_obj["cold_rebill_count"] += 1
        w_obj["cold_rebill_tokens"] += in_t
        w_obj["cold_rebill_usd"] += u_in


def _finalize_window_stats(st: dict[str, Any]) -> dict[str, Any]:
    tot_in = st["uncached_input"] + st["cache_read"]
    st["total_tokens"] = tot_in + st["output_tokens"]
    st["cache_hit_pct"] = round(st["cache_read"] / tot_in * 100.0, 1) if tot_in > 0 else None
    weighted = st["uncached_input"] * 1.0 + st["cache_read"] * 0.1 + st["output_tokens"] * 4.0
    st["weighted_burn_m"] = round(weighted / 1_000_000.0, 2)
    st["api_usd"] = st["usd_uncached_in"] + st["usd_cache_read"] + st["usd_output"]
    return st


def _load_all_agy_turns(agy_dir: Path | str | None = None) -> list[dict[str, Any]]:
    """Fast read-only loader returning all PLANNER_RESPONSE numeric turns sorted chronologically."""
    base = Path(agy_dir) if agy_dir else (Path.home() / ".gemini" / "antigravity")
    brain_dir = base / "brain"
    if not brain_dir.exists():
        return []
    turns: list[dict[str, Any]] = []
    for conv_dir in brain_dir.iterdir():
        if not conv_dir.is_dir():
            continue
        tp = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
        if not tp.exists():
            continue
        try:
            with tp.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    if not isinstance(obj, dict) or obj.get("type") != "PLANNER_RESPONSE":
                        continue
                    dt = _parse_iso_dt(obj.get("created_at"))
                    if dt is None:
                        continue
                    m_id = model_id(obj.get("model"))
                    in_t = token_count(obj.get("input_tokens"))
                    cr_t = token_count(obj.get("cache_read_tokens"))
                    out_t = token_count(obj.get("output_tokens"))
                    think_val = obj.get("thinking")
                    think_len = len(think_val) if isinstance(think_val, str) else 0
                    u_in, u_cr, u_out, u_saved = compute_turn_usd(m_id, in_t, cr_t, out_t, dt)
                    turns.append(
                        {
                            "dt": dt,
                            "iso": dt.isoformat(timespec="seconds"),
                            "model": m_id,
                            "in_t": in_t,
                            "cr_t": cr_t,
                            "out_t": out_t,
                            "has_thinking": think_len > 0,
                            "think_len": think_len,
                            "u_in": u_in,
                            "u_cr": u_cr,
                            "u_out": u_out,
                            "u_saved": u_saved,
                            "is_cold": cr_t == 0 and in_t >= 50_000,
                        }
                    )
        except OSError:
            continue
    turns.sort(key=lambda x: x["dt"])
    return turns


def agy_turns_from_ledger(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Adapt indexed numeric planner events for the existing calibration receipts."""
    turns = []
    for event in events:
        if not event.get("is_billable", True):
            continue
        dt = _parse_iso_dt(event.get("ts"))
        if dt is None:
            continue
        model = event["model"]
        uncached, cached, output = (event[name] for name in ("uncached_input", "cached_input", "output_tokens"))
        usd_in, usd_cache, usd_out, saved = compute_turn_usd(model, uncached, cached, output, dt)
        turns.append({
            "dt": dt, "iso": event["ts"], "model": model,
            "in_t": uncached, "cr_t": cached, "out_t": output, "has_thinking": event["has_thinking"],
            "u_in": usd_in, "u_cr": usd_cache, "u_out": usd_out, "u_saved": saved,
            "is_cold": event["is_cold_rebill"],
        })
    return turns


def _summarize_turn_slice(turn_slice: list[dict[str, Any]]) -> dict[str, Any]:
    """Build a full forensic USD + model×thinking-effort receipt for an arbitrary list of turns."""
    st = _empty_window_stats()
    me_map: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "turns": 0,
            "uncached_input": 0,
            "cache_read": 0,
            "output_tokens": 0,
            "thinking_turns": 0,
            "usd_in": 0.0,
            "usd_cr": 0.0,
            "usd_out": 0.0,
            "api_usd": 0.0,
        }
    )
    effort_usd: dict[str, float] = defaultdict(float)

    for t in turn_slice:
        _add_turn_to_window(st, t["in_t"], t["cr_t"], t["out_t"], t["u_in"], t["u_cr"], t["u_out"], t["u_saved"], t["is_cold"])
        m_id = t["model"]
        base_m, eff = split_agy_model_effort(m_id)
        t_usd = t["u_in"] + t["u_cr"] + t["u_out"]
        b = me_map[m_id]
        b["turns"] += 1
        b["uncached_input"] += t["in_t"]
        b["cache_read"] += t["cr_t"]
        b["output_tokens"] += t["out_t"]
        if t["has_thinking"]:
            b["thinking_turns"] += 1
        b["usd_in"] += t["u_in"]
        b["usd_cr"] += t["u_cr"]
        b["usd_out"] += t["u_out"]
        b["api_usd"] += t_usd
        # Group subagent lightweight models separately from main effort buckets
        eff_key = "hydrogen/sub" if ("hydrogen" in base_m.lower() or "flash" in base_m.lower()) else eff
        effort_usd[eff_key] += t_usd

    _finalize_window_stats(st)
    tot_usd = max(1e-9, sum(v["api_usd"] for v in me_map.values()))

    by_model_effort: list[dict[str, Any]] = []
    for m_id, b in sorted(me_map.items(), key=lambda kv: -kv[1]["api_usd"]):
        base_m, eff = split_agy_model_effort(m_id)
        by_model_effort.append(
            {
                "model": m_id,
                "base_model": base_m,
                "effort": eff,
                "turns": b["turns"],
                "uncached_input": b["uncached_input"],
                "cache_read": b["cache_read"],
                "output_tokens": b["output_tokens"],
                "total_tokens": b["uncached_input"] + b["cache_read"] + b["output_tokens"],
                "thinking_pct": round(b["thinking_turns"] / b["turns"] * 100.0, 1) if b["turns"] else None,
                "api_usd": b["api_usd"],
                "share_pct": round(b["api_usd"] / tot_usd * 100.0, 1) if st["api_usd"] > 0 else 0.0,
            }
        )

    # Determine dominant thinking tier vs mixed tier
    eff_sorted = sorted(effort_usd.items(), key=lambda kv: -kv[1])
    if not eff_sorted or st["api_usd"] <= 0:
        tier_bucket = "none"
        tier_mix_label = "无消耗"
    else:
        top_eff, top_u = eff_sorted[0]
        top_share = round(top_u / tot_usd * 100.0, 1)
        if top_share >= 70.0:
            tier_bucket = top_eff
            tier_mix_label = f"{top_eff} 主导 ({top_share:.0f}%)"
        else:
            tier_bucket = "mixed"
            parts = [f"{k} {round(v / tot_usd * 100.0):.0f}%" for k, v in eff_sorted[:3] if (v / tot_usd) >= 0.08]
            tier_mix_label = "混合 (" + " / ".join(parts) + ")"

    st["by_model_effort"] = by_model_effort
    st["tier_bucket"] = tier_bucket
    st["tier_mix_label"] = tier_mix_label
    return st


def build_5h_and_weekly_blocks(all_turns: list[dict[str, Any]], now_utc: datetime | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Auto-slice chronological turns into realistic rolling 5-hour windows and weekly blocks."""
    now = now_utc or datetime.now(timezone.utc)
    blocks_5h: list[dict[str, Any]] = []
    cur_slice: list[dict[str, Any]] = []
    win_start: datetime | None = None

    for t in all_turns:
        dt = t["dt"]
        if win_start is None or (dt - win_start) >= timedelta(hours=5):
            if cur_slice and win_start is not None:
                blocks_5h.append({"start_dt": win_start, "turns": cur_slice})
            win_start = dt
            cur_slice = [t]
        else:
            cur_slice.append(t)
    if cur_slice and win_start is not None:
        blocks_5h.append({"start_dt": win_start, "turns": cur_slice})

    out_5h: list[dict[str, Any]] = []
    for idx, blk in enumerate(blocks_5h[-12:], start=1):
        s_dt: datetime = blk["start_dt"]
        t_list = blk["turns"]
        e_dt: datetime = t_list[-1]["dt"]
        reset_dt = s_dt + timedelta(hours=5)
        is_active = now < reset_dt
        rem_min = max(0, int(round((reset_dt - now).total_seconds() / 60.0))) if is_active else 0
        rec = _summarize_turn_slice(t_list)
        out_5h.append(
            {
                "block_index": idx,
                "start_ts": s_dt.isoformat(timespec="seconds"),
                "end_ts": e_dt.isoformat(timespec="seconds"),
                "reset_ts": reset_dt.isoformat(timespec="seconds"),
                "is_active": is_active,
                "remaining_min_est": rem_min,
                **rec,
            }
        )
    out_5h.reverse()

    # Weekly buckets (ISO week Mon..Sun in local timezone)
    by_week: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for t in all_turns:
        loc_dt = t["dt"].astimezone()
        iso_y, iso_w, _ = loc_dt.isocalendar()
        wk_key = f"{iso_y}-W{iso_w:02d}"
        by_week[wk_key].append(t)

    out_weekly: list[dict[str, Any]] = []
    for wk_key in sorted(by_week.keys(), reverse=True)[:8]:
        t_list = by_week[wk_key]
        rec = _summarize_turn_slice(t_list)
        out_weekly.append(
            {
                "week": wk_key,
                "start_ts": t_list[0]["iso"],
                "end_ts": t_list[-1]["iso"],
                **rec,
            }
        )

    return out_5h, out_weekly


def scan_antigravity_local_telemetry(agy_dir: Path | str | None = None, days: int = 7) -> dict[str, Any]:
    """Read-only local scan of ~/.gemini/antigravity/brain/ transcripts (zero prompt/content storage)."""
    base = Path(agy_dir) if agy_dir else (Path.home() / ".gemini" / "antigravity")
    brain_dir = base / "brain"
    if not brain_dir.exists():
        return {
            "available": False,
            "agy_dir": str(base),
            "reason": "未检测到本机 ~/.gemini/antigravity/brain 目录",
            "window_days": days,
            "scanned_conversations": 0,
            "windows": {
                "5h": _empty_window_stats(),
                "24h": _empty_window_stats(),
                "7d": _empty_window_stats(),
                "all": _empty_window_stats(),
            },
            "daily_models": [],
            "daily_usd": [],
            "model_totals": [],
            "tier_drops": [],
            "cold_rebills": [],
            "heavy_sessions": [],
            "error_events": [],
            "thinking_stats": {"main_turns": 0, "thinking_turns": 0, "thinking_pct": None, "avg_thinking_chars": 0, "avg_output_tokens": 0},
            "latest_main_model": "",
            "latest_main_effort": "",
            "subagent_conversations": 0,
            "subagent_turns": 0,
            "pricing_catalog": get_agy_pricing_catalog(),
        }

    now_utc = datetime.now(timezone.utc)
    cutoff_7d = now_utc - timedelta(days=max(1, days))
    cutoff_24h = now_utc - timedelta(hours=24)
    cutoff_5h = now_utc - timedelta(hours=5)
    cutoff_day = cutoff_7d.astimezone().strftime("%Y-%m-%d")

    transcript_files: list[tuple[str, Path]] = []
    for conv_dir in brain_dir.iterdir():
        if not conv_dir.is_dir():
            continue
        tp = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
        if tp.exists():
            transcript_files.append((conv_dir.name, tp))

    all_cids = {cid.lower() for cid, _ in transcript_files}
    subagent_cids: set[str] = set()
    for conv_dir in brain_dir.iterdir():
        be = conv_dir / "browser_evidence"
        if be.exists() and be.is_dir():
            for child in be.iterdir():
                if child.is_dir() and child.name.lower() in all_cids:
                    subagent_cids.add(child.name.lower())

    conv_records: list[dict[str, Any]] = []

    for cid, tp in sorted(transcript_files, key=lambda item: item[1].stat().st_mtime):
        cid_low = cid.lower()
        turns: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        checkpoints = 0
        referenced_cids: set[str] = set()
        saw_invoke_subagent = False

        try:
            with tp.open("r", encoding="utf-8", errors="replace") as fh:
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
                    dt = _parse_iso_dt(obj.get("created_at"))
                    if ev_t == "PLANNER_RESPONSE":
                        for tc in obj.get("tool_calls") or []:
                            if isinstance(tc, dict) and tc.get("name") == "invoke_subagent":
                                saw_invoke_subagent = True
                        if dt is None:
                            continue
                        m_id = model_id(obj.get("model"))
                        in_t = token_count(obj.get("input_tokens"))
                        cr_t = token_count(obj.get("cache_read_tokens"))
                        out_t = token_count(obj.get("output_tokens"))
                        think_val = obj.get("thinking")
                        think_len = len(think_val) if isinstance(think_val, str) else 0
                        turns.append(
                            {
                                "dt": dt,
                                "iso": dt.isoformat(timespec="seconds"),
                                "day": dt.astimezone().strftime("%Y-%m-%d"),
                                "model": m_id,
                                "input_tokens": in_t,
                                "cache_read_tokens": cr_t,
                                "output_tokens": out_t,
                                "thinking_chars": think_len,
                                "has_thinking": think_len > 0,
                            }
                        )
                    elif ev_t == "GENERIC" and saw_invoke_subagent:
                        content = str(obj.get("content") or "")
                        if "conversation" in content.lower():
                            for match in UUID_RE.findall(content):
                                m_low = match.lower()
                                if m_low != cid_low and m_low in all_cids:
                                    referenced_cids.add(m_low)
                    elif ev_t == "CHECKPOINT":
                        if dt is not None and dt >= cutoff_7d:
                            checkpoints += 1
                    elif ev_t == "ERROR_MESSAGE":
                        if dt is None or dt < cutoff_7d:
                            continue
                        kind, status = classify_agy_error(obj)
                        errors.append(
                            {
                                "ts": dt.isoformat(timespec="seconds"),
                                "conv_prefix": cid[:8],
                                "kind": kind,
                                "status": status,
                            }
                        )
        except OSError:
            continue

        subagent_cids.update(referenced_cids)
        if turns or errors:
            conv_records.append(
                {
                    "cid": cid,
                    "cid_low": cid_low,
                    "turns": turns,
                    "errors": errors,
                    "checkpoints": checkpoints,
                }
            )

    win_5h = _empty_window_stats()
    win_24h = _empty_window_stats()
    win_7d = _empty_window_stats()
    win_all = _empty_window_stats()

    daily_map: dict[tuple[str, str, str], dict[str, Any]] = defaultdict(
        lambda: {
            "turns": 0,
            "uncached_input": 0,
            "cache_read": 0,
            "output_tokens": 0,
            "api_usd": 0.0,
            "thinking_turns": 0,
            "thinking_chars": 0,
            "efforts": Counter(),
        }
    )
    daily_usd_map: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "turns": 0,
            "uncached_input": 0,
            "cache_read": 0,
            "output_tokens": 0,
            "usd_in": 0.0,
            "usd_cr": 0.0,
            "usd_out": 0.0,
            "cache_saved_usd": 0.0,
        }
    )
    model_totals_map: dict[tuple[str, str], dict[str, Any]] = defaultdict(
        lambda: {
            "turns": 0,
            "uncached_input": 0,
            "cache_read": 0,
            "output_tokens": 0,
            "api_usd": 0.0,
            "cache_saved_usd": 0.0,
            "thinking_turns": 0,
            "thinking_chars": 0,
        }
    )

    tier_drops: list[dict[str, Any]] = []
    cold_rebills: list[dict[str, Any]] = []
    heavy_sessions: list[dict[str, Any]] = []
    all_errors: list[dict[str, Any]] = []

    main_turns_total = 0
    main_thinking_turns = 0
    main_thinking_chars = 0
    main_output_tokens = 0
    subagent_conversations = 0
    subagent_turns = 0

    latest_main_dt: datetime | None = None
    latest_main_model = ""
    latest_main_effort = ""

    for rec in conv_records:
        cid = rec["cid"]
        turns = rec["turns"]
        all_errors.extend(rec["errors"])

        unique_models = {t["model"] for t in turns}
        is_subagent = rec["cid_low"] in subagent_cids or (
            bool(unique_models)
            and all(("hydrogen" in m.lower() or "flash" in m.lower()) for m in unique_models)
            and len(turns) <= 40
        )
        role = "subagent" if is_subagent else "main_chat"
        recent_turns = [t for t in turns if t["dt"] >= cutoff_7d]
        if is_subagent and recent_turns:
            subagent_conversations += 1
            subagent_turns += len(recent_turns)

        prev_base = ""
        prev_eff = ""
        prev_rank = -1

        for t in turns:
            dt: datetime = t["dt"]
            day_s = t["day"]
            m_id = t["model"]
            base_m, eff = split_agy_model_effort(m_id)
            in_t = t["input_tokens"]
            cr_t = t["cache_read_tokens"]
            out_t = t["output_tokens"]
            is_cold_rebill = cr_t == 0 and in_t >= 50_000
            u_in, u_cr, u_out, u_saved = compute_turn_usd(m_id, in_t, cr_t, out_t, dt)
            turn_usd = u_in + u_cr + u_out

            # All-time window accumulator + daily USD history
            _add_turn_to_window(win_all, in_t, cr_t, out_t, u_in, u_cr, u_out, u_saved, is_cold_rebill)
            du = daily_usd_map[day_s]
            du["turns"] += 1
            du["uncached_input"] += in_t
            du["cache_read"] += cr_t
            du["output_tokens"] += out_t
            du["usd_in"] += u_in
            du["usd_cr"] += u_cr
            du["usd_out"] += u_out
            du["cache_saved_usd"] += u_saved

            # Rolling window accumulators
            for w_cut, w_obj in ((cutoff_5h, win_5h), (cutoff_24h, win_24h), (cutoff_7d, win_7d)):
                if dt >= w_cut:
                    _add_turn_to_window(w_obj, in_t, cr_t, out_t, u_in, u_cr, u_out, u_saved, is_cold_rebill)

            if dt < cutoff_7d:
                continue

            if is_cold_rebill:
                cold_rebills.append(
                    {
                        "ts": t["iso"],
                        "conv_prefix": cid[:8],
                        "role": role,
                        "model": m_id,
                        "input_tokens": in_t,
                        "wasted_usd": round(u_in, 2),
                    }
                )

            if day_s >= cutoff_day:
                dm = daily_map[(day_s, m_id, role)]
                dm["turns"] += 1
                dm["uncached_input"] += in_t
                dm["cache_read"] += cr_t
                dm["output_tokens"] += out_t
                dm["api_usd"] += turn_usd
                if t["has_thinking"]:
                    dm["thinking_turns"] += 1
                    dm["thinking_chars"] += t["thinking_chars"]
                dm["efforts"][eff] += 1

                mt = model_totals_map[(m_id, role)]
                mt["turns"] += 1
                mt["uncached_input"] += in_t
                mt["cache_read"] += cr_t
                mt["output_tokens"] += out_t
                mt["api_usd"] += turn_usd
                mt["cache_saved_usd"] += u_saved
                if t["has_thinking"]:
                    mt["thinking_turns"] += 1
                    mt["thinking_chars"] += t["thinking_chars"]

            if role == "main_chat":
                main_turns_total += 1
                main_output_tokens += out_t
                if t["has_thinking"]:
                    main_thinking_turns += 1
                    main_thinking_chars += t["thinking_chars"]

                if latest_main_dt is None or dt > latest_main_dt:
                    latest_main_dt = dt
                    latest_main_model = m_id
                    latest_main_effort = eff

                cur_rank = EFFORT_RANK.get(eff, -1)
                if prev_base == base_m and prev_rank >= 3 and cur_rank >= 0 and cur_rank < prev_rank:
                    tier_drops.append(
                        {
                            "ts": t["iso"],
                            "conv_prefix": cid[:8],
                            "base_model": base_m,
                            "from_effort": prev_eff,
                            "to_effort": eff,
                        }
                    )
                prev_base, prev_eff, prev_rank = base_m, eff, cur_rank

        if role == "main_chat" and turns:
            last_t = turns[-1]
            ctx_tokens = last_t["input_tokens"] + last_t["cache_read_tokens"]
            if last_t["dt"] >= cutoff_24h and ctx_tokens >= 180_000:
                heavy_sessions.append(
                    {
                        "conv_prefix": cid[:8],
                        "last_ts": last_t["iso"],
                        "model": last_t["model"],
                        "context_tokens": ctx_tokens,
                        "turns": len(turns),
                        "checkpoints": rec["checkpoints"],
                    }
                )

    for w_obj in (win_5h, win_24h, win_7d, win_all):
        _finalize_window_stats(w_obj)

    by_day: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for (day_s, m_id, role), st in daily_map.items():
        tot_in = st["uncached_input"] + st["cache_read"]
        by_day[day_s].append(
            {
                "model": m_id,
                "role": role,
                "turns": st["turns"],
                "uncached_input": st["uncached_input"],
                "cache_read": st["cache_read"],
                "output_tokens": st["output_tokens"],
                "api_usd": round(st["api_usd"], 2),
                "cache_hit_pct": round(st["cache_read"] / tot_in * 100.0, 1) if tot_in > 0 else None,
                "thinking_pct": round(st["thinking_turns"] / st["turns"] * 100.0, 1) if st["turns"] > 0 else None,
            }
        )

    daily_models = []
    for day_s in sorted(by_day.keys())[-days:]:
        entries = sorted(by_day[day_s], key=lambda x: (x["role"] != "main_chat", -x["api_usd"], -x["turns"]))
        daily_models.append({"day": day_s, "models": entries})

    daily_usd = []
    for day_s in sorted(daily_usd_map.keys())[-14:]:
        du = daily_usd_map[day_s]
        tot_usd = round(du["usd_in"] + du["usd_cr"] + du["usd_out"], 2)
        daily_usd.append(
            {
                "day": day_s,
                "turns": du["turns"],
                "total_tokens": du["uncached_input"] + du["cache_read"] + du["output_tokens"],
                "uncached_input": du["uncached_input"],
                "cache_read": du["cache_read"],
                "output_tokens": du["output_tokens"],
                "usd_in": round(du["usd_in"], 2),
                "usd_cr": round(du["usd_cr"], 2),
                "usd_out": round(du["usd_out"], 2),
                "api_usd": tot_usd,
                "cache_saved_usd": round(du["cache_saved_usd"], 2),
            }
        )

    model_totals = []
    for (m_id, role), st in sorted(
        model_totals_map.items(), key=lambda kv: (kv[0][1] != "main_chat", -kv[1]["api_usd"])
    ):
        tot_in = st["uncached_input"] + st["cache_read"]
        r_in, r_cr, r_out, fam = get_model_api_rates(m_id)
        model_totals.append(
            {
                "model": m_id,
                "family": fam,
                "role": role,
                "turns": st["turns"],
                "uncached_input": st["uncached_input"],
                "cache_read": st["cache_read"],
                "output_tokens": st["output_tokens"],
                "api_usd": round(st["api_usd"], 2),
                "cache_saved_usd": round(st["cache_saved_usd"], 2),
                "rate_label": f"${r_in:g} / ${r_cr:g} / ${r_out:g}",
                "cache_hit_pct": round(st["cache_read"] / tot_in * 100.0, 1) if tot_in > 0 else None,
                "thinking_pct": round(st["thinking_turns"] / st["turns"] * 100.0, 1) if st["turns"] > 0 else None,
            }
        )

    cold_rebills.sort(key=lambda x: x["ts"], reverse=True)
    tier_drops.sort(key=lambda x: x["ts"], reverse=True)
    heavy_sessions.sort(key=lambda x: x["context_tokens"], reverse=True)
    all_errors.sort(key=lambda x: x["ts"], reverse=True)

    thinking_stats = {
        "main_turns": main_turns_total,
        "thinking_turns": main_thinking_turns,
        "thinking_pct": round(main_thinking_turns / main_turns_total * 100.0, 1) if main_turns_total > 0 else None,
        "avg_thinking_chars": round(main_thinking_chars / main_thinking_turns, 1) if main_thinking_turns > 0 else 0,
        "avg_output_tokens": round(main_output_tokens / main_turns_total, 1) if main_turns_total > 0 else 0,
    }

    # Auto-slice chronological turns into realistic 5h windows & weekly blocks (for Medium vs XHigh inspection)
    all_chrono_turns = _load_all_agy_turns(base)
    session_blocks_5h, weekly_blocks = build_5h_and_weekly_blocks(all_chrono_turns, now_utc=now_utc)

    return {
        "available": True,
        "agy_dir": str(base),
        "window_days": days,
        "scanned_conversations": len(conv_records),
        "windows": {"5h": win_5h, "24h": win_24h, "7d": win_7d, "all": win_all},
        "daily_models": daily_models,
        "daily_usd": daily_usd,
        "model_totals": model_totals,
        "session_blocks_5h": session_blocks_5h,
        "weekly_blocks": weekly_blocks,
        "tier_drops": tier_drops[:15],
        "cold_rebills": cold_rebills[:15],
        "heavy_sessions": heavy_sessions[:8],
        "error_events": all_errors[:15],
        "thinking_stats": thinking_stats,
        "latest_main_model": latest_main_model,
        "latest_main_effort": latest_main_effort,
        "subagent_conversations": subagent_conversations,
        "subagent_turns": subagent_turns,
        "pricing_catalog": get_agy_pricing_catalog(),
    }


def compute_agy_usd_in_range(
    start_dt: datetime,
    end_dt: datetime,
    agy_dir: Path | str | None = None,
    preloaded_turns: list[dict[str, Any]] | None = None,
    *,
    include_start: bool = True,
    gemini_only: bool = True,
) -> dict[str, Any]:
    """Compute exact official API USD + model×thinking-effort receipt for turns in [start_dt, end_dt]."""
    turns = preloaded_turns if preloaded_turns is not None else _load_all_agy_turns(agy_dir)
    selected = [
        t for t in turns
        if (start_dt < t["dt"] or (include_start and t["dt"] == start_dt))
        and t["dt"] <= end_dt
        and (not gemini_only or is_agy_gemini_pool_model(t.get("base_model") or t.get("model")))
    ]
    return _summarize_turn_slice(selected)


def grade_lucky_account(window_type: str, implied_full_usd: float | None) -> dict[str, str]:
    """Honest, transparent rating of implied full-quota USD value."""
    if implied_full_usd is None or implied_full_usd <= 0:
        return {
            "tone": "info",
            "label": "待校准",
            "detail": "记录一次当前云端剩余 % 后即可自动换算满额刀乐价值。",
        }
    if window_type == "weekly":
        if implied_full_usd >= 150.0:
            return {"tone": "good", "label": "🔥 欧皇超大周池", "detail": f"推算每周满额约 ${implied_full_usd:.1f}，单周即可跑出 $19.99 月费的 {implied_full_usd / 19.99:.1f}× 价值！"}
        if implied_full_usd >= 85.0:
            return {"tone": "good", "label": "✨ 丰厚主力周池", "detail": f"推算每周满额约 ${implied_full_usd:.1f}，含金量远超常规个人订阅成本。"}
        if implied_full_usd >= 45.0:
            return {"tone": "info", "label": "✓ 标准周池", "detail": f"推算每周满额约 ${implied_full_usd:.1f}，处于常规健康区间。"}
        return {"tone": "warn", "label": "偏紧 / 需核对跨设备", "detail": f"本机推算每周约 ${implied_full_usd:.1f}（若本周曾在网页/手机 Gemini 消费，云端额度也会扣减）。"}

    # 5-hour window rating
    if implied_full_usd >= 30.0:
        return {"tone": "good", "label": "🔥 欧皇顶级 5h 池", "detail": f"推算单轮 5h 满额高达 ${implied_full_usd:.2f}（约 Codex Plus 5h 的 {implied_full_usd / 9.5:.1f}×），含金量拉满！"}
    if implied_full_usd >= 18.0:
        return {"tone": "good", "label": "✨ 高含金量 5h 池", "detail": f"推算单轮 5h 满额约 ${implied_full_usd:.2f}（约 Codex Plus 5h 的 {implied_full_usd / 9.5:.1f}×），相当幸运！"}
    if implied_full_usd >= 10.0:
        return {"tone": "info", "label": "✓ 标准 5h 池", "detail": f"推算单轮 5h 满额约 ${implied_full_usd:.2f}，与主流 Pro/Plus 5h 额度相当。"}
    return {"tone": "warn", "label": "偏紧或含跨设备消耗", "detail": f"本机推算 5h 约 ${implied_full_usd:.2f}（若同窗口在其他设备/网页用过或填写的回血时间有偏差，会拉低估算）。"}


def _confidence_for_delta(delta_pct: float) -> str:
    if delta_pct >= 20.0:
        return "high"
    if delta_pct >= 10.0:
        return "medium"
    return "low"


def calibrate_agy_quota_snapshot(
    remaining_pct: float,
    window_type: str = "5h",
    minutes_to_reset: float | None = None,
    observed_at_iso: str | None = None,
    window_start_iso: str | None = None,
    note: str = "",
    agy_dir: Path | str | None = None,
    *,
    preloaded_turns: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Calibrate a cloud remaining-% observation with full per-(model×effort) forensic receipt."""
    rem = max(0.0, min(100.0, float(remaining_pct)))
    used_pct = 100.0 - rem
    end_dt = _parse_iso_dt(observed_at_iso) if observed_at_iso else datetime.now(timezone.utc)
    if end_dt is None:
        end_dt = datetime.now(timezone.utc)

    w_type = "weekly" if window_type == "weekly" else "5h"
    explicit_start = _parse_iso_dt(window_start_iso) if window_start_iso else None
    if explicit_start is not None and explicit_start < end_dt:
        start_dt = explicit_start
    elif w_type == "5h":
        if minutes_to_reset is not None and 0 <= float(minutes_to_reset) <= 300:
            elapsed_min = max(1.0, 300.0 - float(minutes_to_reset))
            start_dt = end_dt - timedelta(minutes=elapsed_min)
        else:
            start_dt = end_dt - timedelta(hours=5)
    else:
        if minutes_to_reset is not None and 0 <= float(minutes_to_reset) <= 10080:
            elapsed_min = max(1.0, 10080.0 - float(minutes_to_reset))
            start_dt = end_dt - timedelta(minutes=elapsed_min)
        else:
            start_dt = end_dt - timedelta(days=7)

    stats = compute_agy_usd_in_range(start_dt, end_dt, agy_dir=agy_dir, preloaded_turns=preloaded_turns)
    measured_usd = float(stats["api_usd"])
    implied_full = measured_usd / (used_pct / 100.0) if used_pct >= 1.0 and measured_usd > 0 else None
    usd_per_pct = measured_usd / used_pct if used_pct >= 1.0 and measured_usd > 0 else None
    lucky = grade_lucky_account(w_type, implied_full)

    return {
        "ts": iso_utc(end_dt),
        "window_type": w_type,
        "remaining_pct": rem,
        "used_pct": used_pct,
        "minutes_to_reset": float(minutes_to_reset) if minutes_to_reset is not None else None,
        "window_start_ts": iso_utc(start_dt),
        "measured_turns": stats["turns"],
        "measured_tokens": stats["total_tokens"],
        "measured_usd": measured_usd,
        "usd_uncached_in": stats["usd_uncached_in"],
        "usd_cache_read": stats["usd_cache_read"],
        "usd_output": stats["usd_output"],
        "cold_rebill_usd": stats["cold_rebill_usd"],
        "by_model_effort": stats["by_model_effort"],
        "tier_bucket": stats["tier_bucket"],
        "tier_mix_label": stats["tier_mix_label"],
        "confidence": _confidence_for_delta(used_pct),
        "usd_per_pct": usd_per_pct,
        "implied_full_usd": implied_full,
        "lucky": lucky,
    }


def _weighted_full_usd(intervals: list[dict[str, Any]]) -> float | None:
    """Delta-% weighted average implied 100% full USD (equals total_usd / (total_pct / 100))."""
    valid = [x for x in intervals if x.get("delta_pct", 0) > 0 and x.get("measured_usd", 0) > 0]
    if not valid:
        return None
    tot_usd = sum(float(x["measured_usd"]) for x in valid)
    tot_pct = sum(float(x["delta_pct"]) for x in valid)
    return round(tot_usd / (tot_pct / 100.0), 2) if tot_pct > 0 else None


def _evaluate_shrinkage(intervals: list[dict[str, Any]], label_prefix: str) -> dict[str, Any]:
    """Compare earlier baseline cycles vs recent cycles to detect silent Google quota shrinkage."""
    reliable = [x for x in intervals if x.get("confidence") in ("high", "medium") and x.get("implied_full_usd")]
    reliable.sort(key=lambda x: x["end_ts"])
    n = len(reliable)
    if n < 3:
        return {
            "status": "collecting",
            "tone": "info",
            "samples": n,
            "baseline_usd": _weighted_full_usd(reliable),
            "recent_usd": None,
            "change_pct": None,
            "label": f"{label_prefix}采样积累中 ({n}/3 组高置信区间)",
            "detail": "收集满 3 组以上 Δ%≥10% 的跨周期校准区间（同周期记前后两点最准）后，自动对比早期基线与近期均值，精准抓出谷歌是否暗砍额度。",
        }

    split = max(1, n // 2)
    base_grp = reliable[:split]
    rec_grp = reliable[split:]
    base_usd = _weighted_full_usd(base_grp)
    rec_usd = _weighted_full_usd(rec_grp)
    if not base_usd or not rec_usd:
        return {
            "status": "collecting",
            "tone": "info",
            "samples": n,
            "baseline_usd": base_usd,
            "recent_usd": rec_usd,
            "change_pct": None,
            "label": f"{label_prefix}待补充有效样本",
            "detail": "有效消耗金额不足，请继续积累跨周期样本。",
        }

    chg = round((rec_usd - base_usd) / base_usd * 100.0, 1)
    if chg <= -15.0:
        return {
            "status": "shrunk",
            "tone": "bad",
            "samples": n,
            "baseline_usd": base_usd,
            "recent_usd": rec_usd,
            "change_pct": chg,
            "label": f"⚠️ {label_prefix}疑似暗砍额度 ({chg:+.1f}%)",
            "detail": f"早期 {len(base_grp)} 组加权满额 ${base_usd:.2f} → 近期 {len(rec_grp)} 组降至 ${rec_usd:.2f}（缩水 {abs(chg):.1f}%）。请同时核对下方 XHigh vs Medium 档位构成，排除切换思考强度或跨设备消费的影响。",
        }
    if chg >= 15.0:
        return {
            "status": "expanded",
            "tone": "good",
            "samples": n,
            "baseline_usd": base_usd,
            "recent_usd": rec_usd,
            "change_pct": chg,
            "label": f"✨ {label_prefix}额度池放宽 ({chg:+.1f}%)",
            "detail": f"早期 {len(base_grp)} 组加权满额 ${base_usd:.2f} → 近期 {len(rec_grp)} 组升至 ${rec_usd:.2f}。",
        }
    return {
        "status": "stable",
        "tone": "good",
        "samples": n,
        "baseline_usd": base_usd,
        "recent_usd": rec_usd,
        "change_pct": chg,
        "label": f"✓ {label_prefix}额度池稳定 ({chg:+.1f}%)",
        "detail": f"早期 {len(base_grp)} 组加权满额 ${base_usd:.2f} vs 近期 {len(rec_grp)} 组 ${rec_usd:.2f}，波动在正常 ±15% 误差区间内，未发现谷歌暗砍迹象。",
    }


def analyze_agy_calibrations(
    snapshots: list[dict[str, Any]],
    agy_dir: Path | str | None = None,
    *,
    preloaded_turns: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compute two-point differential intervals, per-effort USD/1% comparison, and shrinkage detection."""
    all_turns = preloaded_turns if preloaded_turns is not None else _load_all_agy_turns(agy_dir)
    intervals: list[dict[str, Any]] = []

    for w_type in ("5h", "weekly"):
        max_span_sec = 5.1 * 3600 if w_type == "5h" else 7.1 * 86400
        snaps = [s for s in snapshots if (s.get("window_type") or "5h") == w_type]
        snaps.sort(key=lambda s: str(s.get("ts") or ""))

        paired_end_ids: set[Any] = set()
        # 1. Two-point differential intervals (prev_snap -> cur_snap in same cycle)
        for prev, cur in zip(snaps, snaps[1:]):
            dt1 = _parse_iso_dt(prev.get("ts"))
            dt2 = _parse_iso_dt(cur.get("ts"))
            if not dt1 or not dt2:
                continue
            reset1, reset2 = agy_anchor_reset(prev, dt1), agy_anchor_reset(cur, dt2)
            if reset1 and dt2 >= reset1:
                continue
            if reset1 and reset2 and abs((reset2 - reset1).total_seconds()) > 60:
                continue
            span = (dt2 - dt1).total_seconds()
            rem1 = float(prev.get("remaining_pct", 100.0))
            rem2 = float(cur.get("remaining_pct", 100.0))
            delta_pct = round(rem1 - rem2, 2)
            if 60.0 <= span <= max_span_sec and delta_pct >= 1.0:
                rec = compute_agy_usd_in_range(dt1, dt2, preloaded_turns=all_turns, include_start=False)
                m_usd = float(rec["api_usd"])
                if m_usd > 0:
                    paired_end_ids.add(cur.get("id"))
                    intervals.append(
                        {
                            "mode": "diff",
                            "window_type": w_type,
                            "start_ts": dt1.isoformat(timespec="seconds"),
                            "end_ts": dt2.isoformat(timespec="seconds"),
                            "start_pct": rem1,
                            "end_pct": rem2,
                            "delta_pct": delta_pct,
                            "measured_turns": rec["turns"],
                            "measured_tokens": rec["total_tokens"],
                            "measured_usd": m_usd,
                            "cold_rebill_usd": rec["cold_rebill_usd"],
                            "usd_per_pct": m_usd / delta_pct,
                            "implied_full_usd": m_usd / (delta_pct / 100.0),
                            "confidence": _confidence_for_delta(delta_pct),
                            "tier_bucket": rec["tier_bucket"],
                            "tier_mix_label": rec["tier_mix_label"],
                            "by_model_effort": rec["by_model_effort"],
                        }
                    )

        # 2. Standalone single-point calibrations (for cycles without a diff pair)
        for s in snaps:
            if s.get("id") in paired_end_ids:
                continue
            used = float(s.get("used_pct", 0.0))
            if used < 1.0:
                continue
            dt_s = _parse_iso_dt(s.get("window_start_ts"))
            dt_e = _parse_iso_dt(s.get("ts"))
            if not dt_s or not dt_e or dt_e <= dt_s:
                continue
            rec = compute_agy_usd_in_range(dt_s, dt_e, preloaded_turns=all_turns)
            m_usd = float(rec["api_usd"])
            if m_usd <= 0:
                continue
            intervals.append(
                {
                    "mode": "single",
                    "window_type": w_type,
                    "start_ts": dt_s.isoformat(timespec="seconds"),
                    "end_ts": dt_e.isoformat(timespec="seconds"),
                    "start_pct": 100.0,
                    "end_pct": float(s.get("remaining_pct", 0.0)),
                    "delta_pct": used,
                    "measured_turns": rec["turns"],
                    "measured_tokens": rec["total_tokens"],
                    "measured_usd": m_usd,
                    "cold_rebill_usd": rec["cold_rebill_usd"],
                    "usd_per_pct": m_usd / used,
                    "implied_full_usd": m_usd / (used / 100.0),
                    "confidence": _confidence_for_delta(used),
                    "tier_bucket": rec["tier_bucket"],
                    "tier_mix_label": rec["tier_mix_label"],
                    "by_model_effort": rec["by_model_effort"],
                }
            )

    intervals.sort(key=lambda x: x["end_ts"], reverse=True)
    iv_5h = [x for x in intervals if x["window_type"] == "5h"]
    iv_wk = [x for x in intervals if x["window_type"] == "weekly"]

    rel_5h = [x for x in iv_5h if x["confidence"] in ("high", "medium")]
    rel_wk = [x for x in iv_wk if x["confidence"] in ("high", "medium")]

    avg_5h = _weighted_full_usd(rel_5h) or _weighted_full_usd(iv_5h)
    avg_wk = _weighted_full_usd(rel_wk) or _weighted_full_usd(iv_wk)

    # Tier comparison (XHigh vs High vs Medium vs Mixed) on 5h intervals
    tier_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for iv in iv_5h:
        tier_groups[iv["tier_bucket"]].append(iv)
    by_tier: list[dict[str, Any]] = []
    for tb, lst in sorted(tier_groups.items(), key=lambda kv: -sum(x["delta_pct"] for x in kv[1])):
        w_full = _weighted_full_usd(lst)
        tot_p = round(sum(x["delta_pct"] for x in lst), 1)
        tot_u = round(sum(x["measured_usd"] for x in lst), 2)
        by_tier.append(
            {
                "tier": tb,
                "samples": len(lst),
                "total_pct": tot_p,
                "total_usd": tot_u,
                "weighted_full_usd": w_full,
                "usd_per_pct": round(w_full / 100.0, 4) if w_full else None,
            }
        )

    return {
        "intervals": intervals[:30],
        "by_tier_5h": by_tier,
        "summary": {
            "samples_5h": len(iv_5h),
            "reliable_samples_5h": len(rel_5h),
            "avg_5h_full_usd": avg_5h,
            "lucky_5h": grade_lucky_account("5h", avg_5h),
            "shrinkage_5h": _evaluate_shrinkage(iv_5h, "5h 窗口"),
            "samples_weekly": len(iv_wk),
            "reliable_samples_weekly": len(rel_wk),
            "avg_weekly_full_usd": avg_wk,
            "lucky_weekly": grade_lucky_account("weekly", avg_wk),
            "shrinkage_weekly": _evaluate_shrinkage(iv_wk, "每周窗口"),
        },
    }


def evaluate_agy_degrade_verdict(
    google_geo: dict[str, Any],
    agy: dict[str, Any],
) -> dict[str, Any]:
    """Synthesize an honest 4-axis verdict for Antigravity model integrity, CoT depth, and USD/cache health."""
    country = google_geo.get("country_version") or ""
    yt_gl = google_geo.get("youtube_gl") or ""
    sent_to_cn = bool(google_geo.get("is_sent_to_cn"))
    captcha = bool(google_geo.get("google_captcha"))
    gemini_ok = bool(google_geo.get("gemini_ok"))

    # Axis 1: Google Region & Risk
    if sent_to_cn:
        geo_status = "bad"
        geo_label = "疑似送中!"
        geo_detail = f"Google 官方条款归属判定为 {country or 'China'}（GL: {yt_gl or '--'}），Antigravity 可能受区域限制或触发风控"
    elif captcha:
        geo_status = "warn"
        geo_label = "触发验证码"
        geo_detail = f"条款归属 {country or '--'}（GL: {yt_gl or '--'}），但 Google 搜索触发了验证码，建议留意 IP 评分"
    elif country:
        geo_status = "good"
        geo_label = f"{country} · 零验证码"
        geo_detail = f"Google 官方条款归属 {country}（YouTube GL: {yt_gl or '--'}），Gemini {'已解锁' if gemini_ok else '待复核'}，无送中与验证码风险"
    else:
        geo_status = "warn"
        geo_label = "归属待复测"
        geo_detail = "未能从 policies.google.com/terms 解析到国家版本，请检查代理连通性"

    score = 100
    if geo_status == "bad":
        score -= 40
    elif geo_status == "warn":
        score -= 12

    attributions: list[dict[str, str]] = []

    if not agy.get("available"):
        return {
            "overall_status": "bad" if geo_status == "bad" else "warn",
            "overall_title": "未发现本机 Antigravity 日志（仅网络层检测）",
            "overall_summary": agy.get("reason") or geo_detail,
            "health_score": max(0, score),
            "axes": [
                {"id": "google_geo", "name": "1. Google 归属与风控（防送中）", "status": geo_status, "badge": geo_label, "detail": geo_detail},
                {"id": "model_tier", "name": "2. 真实模型与思考档位", "status": "info", "badge": "无本地日志", "detail": agy.get("reason", "")},
            ],
            "attributions": attributions,
        }

    latest_m = agy.get("latest_main_model") or "未知"
    latest_eff = agy.get("latest_main_effort") or "default"
    tier_drops = agy.get("tier_drops") or []
    t_stats = agy.get("thinking_stats") or {}
    wins = agy.get("windows") or {}
    w5 = wins.get("5h") or {}
    w24 = wins.get("24h") or {}
    w_all = wins.get("all") or {}
    heavy = agy.get("heavy_sessions") or []
    errs = agy.get("error_events") or []
    quota_errs = [e for e in errs if e.get("kind") == "quota_or_429"]

    # Axis 2: Real Model & Thinking-Tier Integrity
    if tier_drops:
        last_drop = tier_drops[0]
        model_status = "warn"
        model_label = f"档位回落 ({last_drop['from_effort']}→{last_drop['to_effort']})"
        model_detail = (
            f"当前主对话实际执行 {latest_m}；近 {agy.get('window_days', 7)} 天检测到 {len(tier_drops)} 次同对话思考档位下降"
            f"（最近: {last_drop['base_model']} 从 {last_drop['from_effort']} 降至 {last_drop['to_effort']}）"
        )
        score -= 12
    else:
        model_status = "good"
        model_label = f"满档运行 ({latest_eff})"
        sub_note = (
            f"；另有 {agy.get('subagent_conversations', 0)} 个子代理会话（{agy.get('subagent_turns', 0)} 轮）"
            if agy.get("subagent_turns", 0) > 0
            else ""
        )
        model_detail = f"当前主对话实际执行 {latest_m}，近 {agy.get('window_days', 7)} 天无同对话思考档位静默回落{sub_note}"

    # Axis 3: CoT Thinking Depth & Error Health
    main_turns = int(t_stats.get("main_turns") or 0)
    think_pct = t_stats.get("thinking_pct")
    avg_chars = t_stats.get("avg_thinking_chars") or 0
    avg_out = t_stats.get("avg_output_tokens") or 0

    if main_turns == 0:
        cot_status = "info"
        cot_label = "样本不足"
        cot_detail = "近 7 天暂无主对话 PLANNER_RESPONSE 记录"
    elif quota_errs and len(quota_errs) >= 3:
        cot_status = "bad"
        cot_label = f"限流/报错 ({len(quota_errs)}次)"
        cot_detail = f"近 7 天主对话 {main_turns} 轮（思考触发率 {think_pct}%），但检测到 {len(quota_errs)} 次 429/额度受限报错"
        score -= 22
    elif think_pct is not None and think_pct < 25.0 and main_turns >= 8 and latest_eff in ("high", "xhigh"):
        cot_status = "bad"
        cot_label = f"思考缩水 ({think_pct}%)"
        cot_detail = f"当前为 {latest_eff} 档，但近 {main_turns} 轮主对话仅 {think_pct}% 触发思考链，疑似推理缩水！"
        score -= 25
    elif think_pct is not None and think_pct < 50.0 and main_turns >= 8:
        cot_status = "warn"
        cot_label = f"思考偏轻 ({think_pct}%)"
        cot_detail = f"近 {main_turns} 轮主对话思考触发率 {think_pct}%（平均 {int(avg_chars)} 字思考 / {int(avg_out)} 输出 tok）"
        score -= 6
    else:
        cot_status = "good"
        cot_label = f"思考饱满 ({think_pct}%)"
        cot_detail = f"近 {main_turns} 轮主对话思考触发率 {think_pct}%，平均思考 {int(avg_chars)} 字符 / 输出 {int(avg_out)} tok，429 限流 {len(quota_errs)} 次"

    # Axis 4: 5h Official API USD Burn & Cache Efficiency
    w5_rebills = int(w5.get("cold_rebill_count") or 0)
    w5_rebill_usd = float(w5.get("cold_rebill_usd") or 0.0)
    w5_hit = w5.get("cache_hit_pct")
    w5_usd = float(w5.get("api_usd") or 0.0)
    w24_rebills = int(w24.get("cold_rebill_count") or 0)

    if w5_rebills >= 2 or w5_rebill_usd >= 1.2:
        burn_status = "bad"
        burn_label = f"5h ${w5_usd:.2f} · 失血 ${w5_rebill_usd:.2f}"
        burn_detail = (
            f"近 5h 折合官方 API ${w5_usd:.2f}，其中 {w5_rebills} 次大上下文冷重算白白多花了 ${w5_rebill_usd:.2f}！"
            f"建议及时 /compact 或新开短会话"
        )
        score -= 20
    elif w5_rebills == 1 or heavy:
        burn_status = "warn"
        burn_label = f"5h ${w5_usd:.2f} (命中 {w5_hit if w5_hit is not None else '--'}%)"
        burn_detail = (
            f"近 5h 折合官方 API ${w5_usd:.2f}（缓存命中 {w5_hit if w5_hit is not None else '--'}%），"
            f"检测到 {w5_rebills} 次冷重算 / {len(heavy)} 个超长上下文会话"
        )
        score -= 8
    else:
        burn_status = "good"
        burn_label = f"5h ${w5_usd:.2f} · 缓存健康"
        burn_detail = (
            f"近 5h 折合官方 API ${w5_usd:.2f}（累计历史已跑出 ${float(w_all.get('api_usd') or 0.0):.2f}，"
            f"Prompt Cache 已帮你省下 ${float(w_all.get('cache_saved_usd') or 0.0):.1f}）"
        )

    # Clear transparent attributions
    if tier_drops:
        d0 = tier_drops[0]
        attributions.append(
            {
                "tone": "warn",
                "title": f"检测到同对话思考档位变化：{d0['base_model']}（{d0['from_effort']} → {d0['to_effort']}）",
                "detail": "同会话中途思考档位从高档回落至中/低档（例如更新后默认档位重置，或手动切换）。这不是静默换成小模型，但推理深度会变浅。",
            }
        )
    if w5_rebills > 0 or w24_rebills > 0:
        attributions.append(
            {
                "tone": "bad" if w5_rebills >= 2 else "warn",
                "title": f"大上下文「缓存失血」浪费（近 5h: {w5_rebills} 次 / ${w5_rebill_usd:.2f} · 近 24h: {w24_rebills} 次）",
                "detail": "当长会话（如 300K~400K）遇到重启/切模型导致 Prompt Cache 失效（cache_read = 0）时，按 Gemini 4 Neon $3/1M 全额重算输入，单轮可直接烧掉 $0.70~$1.20。用 /compact 压缩立竿见影省额度。",
            }
        )
    if agy.get("subagent_turns", 0) > 0:
        attributions.append(
            {
                "tone": "info",
                "title": f"子代理隔离统计：{agy.get('subagent_conversations', 0)} 个子代理会话（共 {agy.get('subagent_turns', 0)} 轮）",
                "detail": "浏览器与研究子代理默认调用 Gemini 4 Hydrogen ($1.50/$0.075/$7.50)，已按独立单价精准核算并与主对话隔离统计。",
            }
        )
    attributions.append(
        {
            "tone": "info",
            "title": "按 2026 年 11 月官方 API 价目表精确换算",
            "detail": "本账本按官方公开单价逐轮精确核算（Gemini 4 Neon 统一 1M 上下文 $3.00/$0.15/$15.00，已实证 input_tokens 为未缓存输入、output_tokens 已含思考 Token）。配合下方「满额刀乐校准器」填入右上角云端剩余 %，即可反推你的真实 5h / 周池满额价值。",
        }
    )

    score = max(0, min(100, score))
    if geo_status == "bad" or cot_status == "bad":
        overall_status = "bad"
        overall_title = "⚠️ 检测到 Antigravity 地区风控或推理异常"
        overall_summary = "至少一项核心指标亮红灯，请查看下方四维诊断与告警明细。"
    elif burn_status == "bad" or model_status == "warn" or burn_status == "warn" or geo_status == "warn" or cot_status == "warn":
        overall_status = "warn"
        overall_title = f"未遭暗换模型 · 累计已跑出 ${float(w_all.get('api_usd') or 0.0):.2f} 官方 API 价值"
        overall_summary = f"主对话当前运行 {latest_m}（思考触发率 {think_pct}%）；近 5h 消耗 ${w5_usd:.2f}，请留意缓存失血或档位变动。"
    else:
        overall_status = "good"
        overall_title = f"✓ 满血透明运行（{latest_m} · 累计已用 ${float(w_all.get('api_usd') or 0.0):.2f}）"
        overall_summary = "Google 官方归属干净、主对话模型与思考档位一致、思考链饱满且 Prompt Cache 命中健康。"

    return {
        "overall_status": overall_status,
        "overall_title": overall_title,
        "overall_summary": overall_summary,
        "health_score": score,
        "axes": [
            {"id": "google_geo", "name": "1. Google 归属与风控（防送中）", "status": geo_status, "badge": geo_label, "detail": geo_detail},
            {"id": "model_tier", "name": "2. 真实模型与思考档位一致性", "status": model_status, "badge": model_label, "detail": model_detail},
            {"id": "cot_depth", "name": "3. 思考链触发率与限流健康度", "status": cot_status, "badge": cot_label, "detail": cot_detail},
            {"id": "quota_burn", "name": "4. 5h 刀乐消耗与缓存失血", "status": burn_status, "badge": burn_label, "detail": burn_detail},
        ],
        "attributions": attributions,
    }


async def run_agy_degrade_check(
    config: MonitorConfig,
    trigger: str = "manual",
    agy_dir: Path | str | None = None,
    days: int = 7,
) -> dict[str, Any]:
    """Run live Google official geo/CAPTCHA check + read-only local Antigravity transcript audit."""
    ts = utc_now_iso()
    google_geo, agy = await asyncio.gather(
        _probe_google_official_geo(config),
        asyncio.to_thread(scan_antigravity_local_telemetry, agy_dir, days),
    )
    verdict = evaluate_agy_degrade_verdict(google_geo, agy)
    w5 = (agy.get("windows") or {}).get("5h") or {}
    w_all = (agy.get("windows") or {}).get("all") or {}

    return {
        "ts": ts,
        "trigger": trigger,
        "overall_status": verdict["overall_status"],
        "health_score": verdict["health_score"],
        "google_country": google_geo.get("country_version") or "",
        "google_captcha": bool(google_geo.get("google_captcha")),
        "latest_main_model": agy.get("latest_main_model") or "",
        "latest_main_effort": agy.get("latest_main_effort") or "",
        "thinking_pct": (agy.get("thinking_stats") or {}).get("thinking_pct"),
        "burn_5h_weighted_m": w5.get("weighted_burn_m"),
        "burn_5h_usd": w5.get("api_usd"),
        "burn_all_usd": w_all.get("api_usd"),
        "cache_hit_5h_pct": w5.get("cache_hit_pct"),
        "cold_rebills_5h": int(w5.get("cold_rebill_count") or 0),
        "google_geo": google_geo,
        "agy": agy,
        "verdict": verdict,
    }
