"""Build and publish the same local telemetry snapshot for HTTP, SSE and the file bridge."""

import asyncio
import json
import os
import re
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .cognition.canary import DEFAULT_COOLDOWN_SEC, cooldown_remaining, evaluate_canary_history
from .cognition.passive import evaluate_passive_cognition, passive_group_key, select_passive_group
from .cognition.runners import canary_cli_availability
from .db import Database
from .probes.agy_degrade import agy_turns_from_ledger, analyze_agy_calibrations
from .quota.engine import WINDOW_MINUTES, build_codex_live_summary, compute_agy_live_quota, summarize_usage
from .quota.pricing import get_agy_pricing_catalog
from .telemetry import as_utc, iso_utc, token_count
from .telemetry.agy import index_agy_incremental
from .telemetry.codex import index_codex_incremental
from .telemetry.tail import make_event_key

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_BRIDGE_JSON_PATH = Path(
    os.environ.get("NETPULSE_BRIDGE_JSON", str(BASE_DIR / "data" / "dual_telemetry_latest.json"))
)
SYNC_INTERVAL_SEC = 10
_PROVIDERS = ("codex", "antigravity")
_EFFORT_RANK = {"minimal": 0, "low": 1, "medium": 2, "high": 3, "xhigh": 4, "max": 5}


def write_bridge_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=f".{path.name}.", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(payload, stream, ensure_ascii=False, allow_nan=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


async def sync_and_build_summary(
    db: Database,
    *,
    codex_dir: Path | None = None,
    agy_dir: Path | None = None,
    bridge_json_path: Path = DEFAULT_BRIDGE_JSON_PATH,
    force: bool = False,
    canary_binary_overrides: dict | None = None,
    canary_cooldown_sec: int = DEFAULT_COOLDOWN_SEC,
) -> tuple[dict[str, Any], bool]:
    for _ in range(4):
        result = await _build_summary_at_revision(
            db, codex_dir, agy_dir, Path(bridge_json_path), force, canary_binary_overrides, canary_cooldown_sec,
        )
        if result is not None:
            return result
    raise RuntimeError("Telemetry changed during snapshot publication")


async def _build_summary_at_revision(
    db: Database, codex_dir: Path | None, agy_dir: Path | None, path: Path, force: bool,
    canary_binary_overrides: dict | None, canary_cooldown_sec: int,
) -> tuple[dict[str, Any], bool] | None:
    cx_old, ag_old = await asyncio.gather(db.get_telemetry_cursors("codex"), db.get_telemetry_cursors("antigravity"))
    codex, agy = await asyncio.gather(
        asyncio.to_thread(index_codex_incremental, codex_dir, cx_old),
        asyncio.to_thread(index_agy_incremental, agy_dir, ag_old),
    )
    cursors = [("codex", key, row) for key, row in codex["cursors"].items()]
    cursors.extend(("antigravity", key, row) for key, row in agy["cursors"].items())
    events = codex["usage_events"] + agy["usage_events"]
    turns = codex["turn_records"] + agy["turn_records"]
    cached = db.dual_snapshot
    agy_subagents = agy["subagent_sessions"]
    revision = await db.get_dual_monitor_revision()
    changed = False
    new_subagents = agy_subagents and (cached is None or cached["agy_subagents"] != agy_subagents)
    if cursors or events or turns or codex["quota_observations"] or new_subagents or revision == 0:
        revision, changed = await db.commit_telemetry_batch(
            cursors, events, codex["quota_observations"], agy_subagents=agy_subagents, turn_records=turns,
        )

    now = datetime.now(timezone.utc)
    cutoff = iso_utc(now - timedelta(days=7))
    codex_markers = _marker_counts((cx_old | codex["cursors"]).values(), "markers", cutoff)
    agy_markers = _marker_counts((ag_old | agy["cursors"]).values(), "errors", cutoff)
    legacy, agy_check, canary_runs, cli_available, *canary_latest = await asyncio.gather(
        db._latest_json("gpt_degrade_checks"), db._latest_json("agy_degrade_checks"),
        db.get_canary_runs(limit=240),
        asyncio.to_thread(canary_cli_availability, canary_binary_overrides),
        *(db.get_latest_canary_ts(provider) for provider in _PROVIDERS),
    )
    codex_diagnostics, agy_diagnostics = _diagnostic_fields(legacy or {}, agy_check or {})
    if legacy and (legacy_time := as_utc(legacy.get("ts"))) and iso_utc(legacy_time) >= cutoff:
        report = legacy.get("codex") or {}
        codex_markers["quota_or_429"] = max(codex_markers.get("quota_or_429", 0),
                                          token_count(report.get("http_429_count")))
        legacy_reroutes = sum(evt.get("type") != "quota_or_429" for evt in report.get("reroute_events", [])
                              if isinstance(evt, dict))
        codex_markers["reroute"] = max(codex_markers.get("reroute", 0), legacy_reroutes)
    metadata = {
        "configured_model": codex["configured_model"],
        "configured_effort": codex["configured_effort"],
        "is_chatgpt_login": codex["is_chatgpt_login"],
    }
    signature = make_event_key(
        metadata, codex["available"], agy["available"], codex_markers, agy_markers, codex_diagnostics, agy_diagnostics,
        cli_available, [run["run_id"] for run in canary_runs], canary_latest, canary_cooldown_sec,
        [bool(cooldown_remaining(stamp, now, canary_cooldown_sec)) for stamp in canary_latest],
    )
    if (
        cached and cached["summary"]["revision"] == revision
        and cached["signature"] == signature
        and (cached["expires_at"] is None or now < cached["expires_at"])
    ):
        cached["agy_subagents"] = agy_subagents
        if force or path != cached["path"] or not path.is_file():
            if not await db.write_dual_snapshot_if_current(
                revision, lambda: write_bridge_json_atomic(path, cached["summary"]),
            ):
                return None
            cached["path"] = path
        elif await db.get_dual_monitor_revision() != revision:
            return None
        return cached["summary"], False

    turns_since = iso_utc(now - timedelta(days=35))
    usage, snapshots, primary, weekly, cx_turns, ag_turns = await asyncio.gather(
        db.get_usage_events(),
        db.get_agy_quota_snapshots(limit=100),
        db.get_quota_observations("codex", limit=None, window_type="5h"),
        db.get_quota_observations("codex", limit=None, window_type="weekly"),
        db.get_turn_telemetry("codex", turns_since),
        db.get_turn_telemetry("antigravity", turns_since),
    )
    passive = dict(zip(_PROVIDERS, await asyncio.gather(
        _passive_snapshot(db, "codex", cx_turns, now),
        _passive_snapshot(db, "antigravity", ag_turns, now),
    )))
    observations = list(reversed(primary)) + list(reversed(weekly))
    if not changed and (cached is None or cached["summary"]["revision"] == revision):
        next_revision = await db.bump_dual_monitor_revision_if_current(revision)
        if next_revision is None:
            return None
        revision = next_revision
    summary, calibration, expires = await asyncio.to_thread(
        _project_summary, revision, now, usage, snapshots, observations, metadata,
        codex["available"], agy["available"], codex_markers, agy_markers, codex_diagnostics, agy_diagnostics,
        passive, cx_turns + ag_turns, canary_runs, cli_available,
        dict(zip(_PROVIDERS, canary_latest)), canary_cooldown_sec,
    )
    if not await db.write_dual_snapshot_if_current(revision, lambda: write_bridge_json_atomic(path, summary)):
        return None
    db.dual_snapshot = {
        "summary": summary, "signature": signature, "expires_at": expires, "path": path,
        "calibration": calibration, "agy_subagents": agy_subagents,
    }
    return summary, True


async def publish_summary_snapshot(
    db: Database,
    *,
    bridge_json_path: Path = DEFAULT_BRIDGE_JSON_PATH,
    bump_revision: bool = True,
    codex_dir: Path | None = None,
    agy_dir: Path | None = None,
    canary_binary_overrides: dict | None = None,
    canary_cooldown_sec: int = DEFAULT_COOLDOWN_SEC,
) -> dict[str, Any]:
    if bump_revision:
        await db.bump_dual_monitor_revision()
    summary, _ = await sync_and_build_summary(
        db, codex_dir=codex_dir, agy_dir=agy_dir, bridge_json_path=bridge_json_path, force=True,
        canary_binary_overrides=canary_binary_overrides, canary_cooldown_sec=canary_cooldown_sec,
    )
    return summary


def _marker_counts(cursors, key: str, cutoff: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for state in cursors:
        for event in state.get(key, []):
            if event["ts"] >= cutoff:
                kind = event["kind"]
                counts[kind] = counts.get(kind, 0) + 1
    return counts


def _diagnostic_fields(codex: dict, agy: dict) -> tuple[dict[str, Any], dict[str, Any]]:
    codex_fields, agy_fields = {}, {}
    tier = codex.get("pow_tier")
    if tier in ("excellent", "good", "warn", "high_risk", "unknown"):
        codex_fields["pow_tier"] = tier
    difficulty = codex.get("pow_difficulty_hex")
    if isinstance(difficulty, str) and re.fullmatch(r"[0-9a-fA-F]{1,12}", difficulty):
        codex_fields["pow_difficulty_hex"] = difficulty.lower()
    country = agy.get("google_country")
    if isinstance(country, str) and len(country) <= 64 and re.fullmatch(
        r"[A-Z]{2}|[A-Z][a-z]+(?:[ '-](?:[A-Z][a-z]+|and|of|the))*|[\u3400-\u9fff]{1,24}", country,
    ):
        agy_fields["google_country"] = country
    captcha = agy.get("google_captcha")
    if isinstance(captcha, bool):
        agy_fields["google_captcha"] = captcha
    return codex_fields, agy_fields


async def _passive_snapshot(db: Database, provider: str, turns: list[dict], now: datetime) -> dict:
    group = select_passive_group(turns, provider, now)
    key = passive_group_key(provider, *group) if group else None
    previous = await db.get_cognition_baseline(key) if key else None
    frozen = previous["baseline_json"] if previous and previous["frozen"] else None
    status = await asyncio.to_thread(evaluate_passive_cognition, turns, provider, now, frozen_baseline=frozen)
    stats = status.pop("baseline_stats")
    if key and group and status["baseline_frozen"] and frozen is None:
        await db.save_cognition_baseline(key, provider, *group, True, stats)
    return status


def _verdict(provider: str, passive: dict, quota: dict, diagnostics: dict, canary: dict) -> dict:
    is_agy = provider == "antigravity"
    labels = {"5h": "5 小时额度", "weekly": "每周额度"}
    usable = []
    shrinkage, evidence = [], [passive["expert_summary"]]
    if canary.get("expert_summary"):
        evidence.append(canary["expert_summary"])
    for name, window in quota.items():
        remaining = window.get("estimated_remaining_pct" if is_agy else "remaining_pct")
        if remaining is not None and window["confidence"] != "stale":
            usable.append((remaining, labels[name], window))
        anti = window["shrinkage"]
        if anti["status"] == "shrunk":
            shrinkage.append(labels[name])
        if anti.get("detail"):
            evidence.append(f"{labels[name]} · {anti['detail']}")
    if is_agy:
        if country := diagnostics.get("google_country"):
            evidence.append(f"Google 归属 {country}")
        if "google_captcha" in diagnostics:
            evidence.append("Google 验证码 " + ("已触发" if diagnostics["google_captcha"] else "未触发"))
    else:
        if tier := diagnostics.get("pow_tier"):
            evidence.append(f"PoW {tier}")
        if difficulty := diagnostics.get("pow_difficulty_hex"):
            evidence.append(f"PoW 难度 0x{difficulty}")

    tight = False
    if usable:
        remaining, label, _ = min(usable, key=lambda entry: entry[0])
        quota_text = f"{label}还剩 {remaining:.1f}%"
        tight = remaining <= 20 or any(window.get("will_exhaust_before_reset") and window["eta_minutes"] <= 60
                                      for _, _, window in usable)
    else:
        quota_text = "额度等待新读数"
    if shrinkage:
        reduced = "可能收紧" if is_agy else "折算下降"
        quota_text += f"，{'和'.join(shrinkage)}{reduced}"

    status = passive["status"]
    if canary["status"] == "confirmed_degraded":
        tone, badge, behavior = "bad", "🔴 确认真降智", canary["headline"]
        action = "建议换会话或档位，并检查网络节点"
    elif status == "behavior_anomaly":
        tone, badge, behavior = "bad", "🔴 行为异常", "连续三组日常表现偏离平时"
        action = "点击「🧪 考它 5 题」复核实测表现"
    elif shrinkage:
        tone, badge = ("bad", "🔴 疑似暗砍") if is_agy else ("bad", "🔴 额度折算下降")
        behavior = "日常表现有波动" if status == "watch" else "日常表现正在监测"
        action = "建议核对同档位的云端额度与最近消耗"
    elif canary["status"] in ("watch", "sample_quality_insufficient"):
        tone, badge, behavior = "warn", "🟡 盲考波动（待复测）", canary["headline"]
        action = "建议冷却后按同一档位复测"
    elif status == "watch":
        tone, badge, behavior = "warn", "🟡 日常手感预警", "最近的对话表现有些波动"
        action = "建议复核档位，观察下一组对话"
    elif tight:
        tone, badge = "warn", "🟡 额度偏紧"
        behavior = "日常表现平稳" if status == "healthy" else "日常表现基线仍在积累"
        action = "建议留意重置时间，给较长的任务预留额度"
    elif status == "healthy":
        tone, badge, behavior = "good", "🟢 满血正常", "已采样的日常表现平稳"
        action = "可以按平时的节奏继续工作" if usable else "可同步最新额度后安排较长任务"
    else:
        tone, badge, behavior = "info", "🔵 基线积累中", "正在积累日常对话，已有读数会持续更新"
        action = "照常使用，样本充足后会自动判断"
    return {"tone": tone, "badge": badge, "headline": f"{behavior}，{quota_text}。",
            "action_hint": action, "expert_summary": " · ".join(evidence)}


def _project_summary(
    revision: int,
    now: datetime,
    usage: list[dict],
    snapshots: list[dict],
    observations: list[dict],
    config: dict[str, Any],
    codex_available: bool,
    agy_available: bool,
    codex_markers: dict[str, int],
    agy_markers: dict[str, int],
    codex_diagnostics: dict[str, Any],
    agy_diagnostics: dict[str, Any],
    passive: dict[str, dict],
    turn_records: list[dict],
    canary_runs: list[dict],
    cli_available: dict[str, bool],
    canary_latest: dict[str, str | None],
    canary_cooldown_sec: int,
) -> tuple[dict[str, Any], dict[str, Any], datetime | None]:
    codex_usage = [row for row in usage if row["provider"] == "codex"]
    agy_usage = [row for row in usage if row["provider"] == "antigravity"]
    analysis = analyze_agy_calibrations(snapshots, preloaded_turns=agy_turns_from_ledger(agy_usage))
    calibration = {"items": snapshots, **analysis, "pricing_catalog": get_agy_pricing_catalog()}
    calibration_revision = int(make_event_key(calibration)[:12], 16)
    calibration.update(calibration_revision=calibration_revision, dual_revision=revision)
    codex = build_codex_live_summary(codex_usage, observations, now)
    agy_quota = {name: compute_agy_live_quota(name, snapshots, agy_usage, analysis, now_utc=now)
                 for name in WINDOW_MINUTES}
    for name, window in agy_quota.items():
        window["shrinkage"] = analysis["summary"][f"shrinkage_{name}"]
        window["usd_per_pct"] = window["full_pool_usd"] / 100.0 if window["full_pool_usd"] else None
    now_iso = iso_utc(now)
    agy_to_date = [row for row in agy_usage if row["ts"] <= now_iso]
    agy_windows = {"all": summarize_usage(agy_to_date)}
    for name, elapsed in (("5h", 5), ("24h", 24), ("7d", 168)):
        start = iso_utc(now - timedelta(hours=elapsed))
        agy_windows[name] = summarize_usage([row for row in agy_to_date if row["ts"] >= start])
    cx_cog = _cognition(codex_usage, now, "codex", codex_markers)
    ag_cog = _cognition(agy_usage, now, "antigravity", agy_markers)
    summary = {
        "schema_version": 1, "revision": revision, "generated_at": iso_utc(now),
        "sync_interval_sec": SYNC_INTERVAL_SEC,
        "calibration_revision": calibration_revision,
        "codex": {"available": codex_available, **config, **codex, "cognition": {**cx_cog, **codex_diagnostics}},
        "antigravity": {"available": agy_available, "quota": agy_quota, "windows": agy_windows,
                        "cognition": ag_cog, **agy_diagnostics},
        "privacy": {"local_only": True, "raw_text_stored": False},
    }
    for provider, diagnostics in zip(_PROVIDERS, (codex_diagnostics, agy_diagnostics)):
        view = summary[provider]
        view["passive"] = passive[provider]
        model = view["passive"]["model"] or view["cognition"]["model"] or view.get("configured_model", "")
        effort = view["passive"]["effort"] or view["cognition"]["effort"] or view.get("configured_effort", "")
        canary = evaluate_canary_history(canary_runs, provider, active_model=model, active_effort=effort,
                                         now_utc=now, cooldown_sec=canary_cooldown_sec,
                                         cli_available=cli_available[provider])
        latest = as_utc(canary_latest[provider])
        canary["cooldown_until_iso"] = iso_utc(latest + timedelta(seconds=canary_cooldown_sec)) if latest else None
        canary["cooldown_remaining_sec"] = cooldown_remaining(canary_latest[provider], now, canary_cooldown_sec)
        view["canary"] = canary
        view["verdict"] = _verdict(provider, view["passive"], view["quota"], diagnostics, canary)
    expiry = _next_projection_expiry(now, usage, [*codex["quota"].values(), *agy_quota.values()],
                                     turn_records, observations, canary_runs,
                                     [summary[provider]["canary"]["cooldown_until_iso"] for provider in _PROVIDERS])
    return summary, calibration, expiry


def _next_projection_expiry(
    now: datetime, usage: list[dict], windows: list[dict], turns: list[dict], observations: list[dict],
    canary_runs: list[dict], canary_cooldowns: list[str | None],
) -> datetime | None:
    changes = []
    for row in usage:
        at = as_utc(row["ts"])
        if at is None:
            continue
        if at > now:
            changes.append(at)
        for hours in (5, 24, 168):
            end = at + timedelta(hours=hours, microseconds=1)
            if end > now:
                changes.append(end)
    for window in windows:
        reset = as_utc(window.get("resets_at_iso"))
        anchor = as_utc(window.get("anchor_at"))
        end = reset or (anchor + timedelta(minutes=window["window_minutes"]) if anchor else None)
        if end and end > now:
            changes.append(end)
        eta = window.get("eta_minutes")
        if reset and eta is not None and window.get("will_exhaust_before_reset") is True:
            boundary = reset - timedelta(minutes=eta) + timedelta(microseconds=1)
            if boundary > now:
                changes.append(boundary)
    for rows, field, ages in ((turns, "ended_at", (timedelta(days=7), timedelta(days=35))),
                              (observations, "observed_at", (timedelta(hours=1),)),
                              (canary_runs, "ts", (timedelta(days=30),))):
        for row in rows:
            if at := as_utc(row.get(field)):
                if at > now:
                    changes.append(at)
                for age in ages:
                    end = at + age + timedelta(microseconds=1)
                    if end > now:
                        changes.append(end)
    changes.extend(at for stamp in canary_cooldowns if (at := as_utc(stamp)) and at > now)
    return min(changes, default=None)


def _cognition(usage: list[dict], now: datetime, provider: str, markers: dict[str, int]) -> dict[str, Any]:
    latest_ts = iso_utc(now)
    main = [row for row in usage if row["role"] == "main_chat" and row["is_billable"]
            and row["ts"] <= latest_ts]
    latest = main[-1] if main else {}
    cutoff = iso_utc(now - timedelta(days=7))
    recent = [row for row in main if row["ts"] >= cutoff]
    result = {"status": "observed" if recent else "insufficient_data", "requests": len(recent),
              "model": latest.get("model", ""), "effort": latest.get("effort", "")}
    if provider == "codex":
        output = sum(row["output_tokens"] for row in recent)
        result.update(
            reasoning_pct=100.0 * sum(row["reasoning_tokens"] for row in recent) / output if output else None,
            reroutes=markers.get("reroute", 0), http_429_count=markers.get("quota_or_429", 0),
        )
        return result

    last_rank = {}
    drops = 0
    for row in recent:
        key = (row["session_id"], row["base_model"])
        rank = _EFFORT_RANK.get(row["effort"].removeprefix("tiered-"))
        if rank is not None:
            drops += key in last_rank and rank < last_rank[key]
            last_rank[key] = rank
    result.update(thinking_pct=100.0 * sum(row["has_thinking"] for row in recent) / len(recent) if recent else None,
                  tier_drops=drops, errors=sum(markers.values()), quota_errors=markers.get("quota_or_429", 0))
    return result
