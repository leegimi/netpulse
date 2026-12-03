"""In-process tests for cycle calibration, passive turns and snapshot publication."""

import asyncio
import json
import math
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, call, patch

import httpx

from netpulse.app import create_app
from netpulse.cognition.passive import evaluate_passive_cognition, passive_group_key
from netpulse.config import MonitorConfig
from netpulse.dual_monitor import SYNC_INTERVAL_SEC
from netpulse.quota.engine import WINDOW_MINUTES, build_codex_live_summary
from netpulse.telemetry.agy import index_agy_incremental
from netpulse.telemetry.codex import index_codex_incremental
from netpulse.telemetry.tail import make_event_key
from tests.test_dual_monitor_p0 import _agy_transcript, _append_rows, _planner, _token_event, _usage_counts


NOW = datetime(2026, 12, 2, tzinfo=timezone.utc)
PRIVATE = {
    "file": "SENTINEL_P1_PRIVATE_FILE.py",
    "command": "SENTINEL_P1_PRIVATE_COMMAND",
    "patch": "SENTINEL_P1_PRIVATE_PATCH",
    "prompt": "SENTINEL_P1_PRIVATE_PROMPT",
    "prose": "SENTINEL_P1_PRIVATE_PROSE",
    "thinking": "SENTINEL_P1_PRIVATE_THINKING",
    "secret": "SENTINEL_P1_PRIVATE_SECRET",
    "call": "SENTINEL_P1_PRIVATE_CALL",
}
PRIVATE_HASHES = (make_event_key("t", PRIVATE["file"])[:12],
                  make_event_key("call", json.dumps(PRIVATE["call"], ensure_ascii=True)))
LABELS = ["工具一次过", "不反复改稿", "思考扎实", "不断线", "响应不卡"]


def _assert_private(*surfaces):
    for surface in surfaces:
        for private in (*PRIVATE.values(), *PRIVATE_HASHES):
            assert private not in surface


def _observation(at, used, reset, *, limit="codex", window="5h", **credits):
    return {
        "idempotency_key": make_event_key("p1_q", at.isoformat(), reset.isoformat() if reset else None, used, limit, window),
        "provider": "codex", "window_type": window, "limit_id": limit, "window_minutes": WINDOW_MINUTES[window],
        "observed_at": at.isoformat(), "resets_at": reset.isoformat() if reset else None,
        "used_pct": used, "remaining_pct": 100 - used, "source": "codex_rate_limits", "meta": credits,
    }


def _spend(at, usd, *, billable=True):
    return {"provider": "codex", "ts": at.isoformat(), "api_usd": usd, "is_billable": billable}


def _quota(observations, spends, *, now=NOW, window="5h"):
    return build_codex_live_summary(spends, observations, now)["quota"][window]


def test_codex_auto_diff_and_boundaries():
    first, middle, last = (NOW - timedelta(minutes=minute) for minute in (30, 15, 0))
    reset = NOW + timedelta(hours=2)
    start = _observation(first, 20, reset)
    finish = _observation(last, 35, reset + timedelta(seconds=120))
    spends = [_spend(first, 99), _spend(last, 1.5), _spend(last, 80, billable=False),
              _spend(last + timedelta(microseconds=1), 99)]
    live = _quota([finish, start], spends)
    assert live["usd_per_pct"] == 0.10 and live["implied_full_usd"] == 10.0
    cycle, = live["calibrated_cycles"]
    assert cycle["delta_pct"] == 15 and cycle["measured_usd"] == 1.50
    assert live["calibration_source"] == "active_cycle"

    breaks = [
        [start, _observation(last, 35, reset + timedelta(seconds=121))],
        [_observation(first, 20, None), _observation(last, 35, reset)],
        [start, _observation(middle, 18, reset), _observation(last, 27, reset)],
        [_observation(first, 20, reset, has_credits=False), _observation(last, 35, reset, has_credits=True)],
        [_observation(first, 20, reset, has_credits=True, credit_balance=9),
         _observation(middle, 28, reset, has_credits=True, credit_balance=8),
         _observation(last, 43, reset, has_credits=True, credit_balance=8)],
        [_observation(first - timedelta(hours=6), 20, None), _observation(last, 35, None)],
        [start, _observation(middle, 28, reset), _observation(last, 35, reset)],
    ]
    for case in breaks:
        unpaired = _quota(case, spends)
        assert unpaired["calibrated_cycles"] == [] and unpaired["usd_per_pct"] is None

    clean = _quota([start, _observation(middle, 27.5, reset), _observation(last, 35, reset)],
                   [_spend(middle, 0.75), _spend(last, 0.75)])
    assert len(clean["calibrated_cycles"]) == 1 and clean["usd_per_pct"] == 0.10

    # Intermediate turns where integer used_pct does not change must still accumulate into the next tick.
    step1, step2 = first + timedelta(minutes=5), first + timedelta(minutes=10)
    flat_points = [start, _observation(step1, 20, reset), _observation(step2, 20, reset), finish]
    flat_spends = [_spend(step1, 0.50), _spend(step2, 0.50), _spend(last, 0.50)]
    accumulated = _quota(flat_points, flat_spends)
    assert math.isclose(accumulated["implied_full_usd"], 10.0)
    assert math.isclose(accumulated["calibrated_cycles"][0]["measured_usd"], 1.50)

    # Antigravity Gemini Models quota pool must ignore Claude/GPT pool turns.
    from netpulse.probes.agy_degrade import calibrate_agy_quota_snapshot
    from netpulse.quota.engine import compute_agy_live_quota

    agy_turns = [
        {"dt": first + timedelta(minutes=1), "ts": (first + timedelta(minutes=1)).isoformat(), "provider": "antigravity",
         "model": "gemini-4-neon-xhigh", "base_model": "gemini-4-neon", "effort": "xhigh", "role": "main_chat",
         "is_billable": True, "api_usd": 2.0, "in_t": 1000, "cr_t": 0, "out_t": 100,
         "u_in": 0.5, "u_cr": 0.0, "u_out": 1.5, "u_saved": 0.0, "is_cold": False, "has_thinking": True},
        {"dt": first + timedelta(minutes=2), "ts": (first + timedelta(minutes=2)).isoformat(), "provider": "antigravity",
         "model": "claude-opus-5-5-high", "base_model": "claude-opus-5-5", "effort": "high", "role": "main_chat",
         "is_billable": True, "api_usd": 5.0, "in_t": 1000, "cr_t": 0, "out_t": 100,
         "u_in": 1.0, "u_cr": 0.0, "u_out": 4.0, "u_saved": 0.0, "is_cold": False, "has_thinking": True},
    ]
    snap = calibrate_agy_quota_snapshot(
        80.0, window_type="5h", observed_at_iso=last.isoformat(), window_start_iso=first.isoformat(),
        preloaded_turns=agy_turns,
    )
    assert math.isclose(snap["measured_usd"], 2.0) and math.isclose(snap["implied_full_usd"], 10.0)
    live_agy = compute_agy_live_quota(
        "5h",
        [{"id": 1, "ts": first.isoformat(), "window_type": "5h", "remaining_pct": 90.0, "implied_full_usd": 20.0}],
        agy_turns, {"summary": {"avg_5h_full_usd": 20.0}}, now_utc=last,
    )
    assert math.isclose(live_agy["post_anchor_usd"], 2.0) and math.isclose(live_agy["estimated_remaining_pct"], 80.0)


def test_codex_burn_rate_and_eta():
    times = [NOW - timedelta(minutes=minute) for minute in (30, 20, 10, 0)]
    reset = NOW + timedelta(hours=4)
    points = [_observation(at, 20 + 5 * index, reset) for index, at in enumerate(times)]
    costs = [_spend(at, 0.50) for at in times[1:]]
    live = _quota(points, costs)
    assert (live["burn_pct_per_hour"], live["burn_usd_per_hour"], live["eta_minutes"]) == (30.0, 3.0, 130.0)
    assert live["will_exhaust_before_reset"] is True and "2小时10分" in live["eta_label"]
    assert _quota(points[:2], costs)["burn_pct_per_hour"] is None
    assert _quota(points, costs, now=NOW + timedelta(minutes=55))["burn_pct_per_hour"] == 30.0
    assert _quota(points, costs, now=NOW + timedelta(minutes=61))["burn_pct_per_hour"] is None

    near_reset = NOW + timedelta(minutes=35)
    near = [_observation(at, 20 + 5 * index, near_reset) for index, at in enumerate(times)]
    assert _quota(near, costs)["will_exhaust_before_reset"] is False
    assert _quota(near, costs, now=near_reset)["eta_minutes"] is None


def _comparables(amounts, *, window="5h", limit="codex"):
    points, spends = [], []
    spacing = timedelta(minutes=WINDOW_MINUTES[window] + 60)
    for index, amount in enumerate(amounts):
        start = NOW - (len(amounts) - index) * spacing
        last = start + timedelta(minutes=20)
        reset = start + timedelta(minutes=WINDOW_MINUTES[window])
        points.extend((_observation(start, 10, reset, window=window, limit=limit),
                       _observation(last, 25, reset, window=window, limit=limit)))
        spends.append(_spend(last, amount * 0.15))
    return points, spends


def test_codex_bootstrap_pool_shrinkage():
    baseline = [9.8, 10.1, 10.0, 9.9, 10.2, 10.0, 9.9, 10.1]
    for recent, status in (([7.4, 7.5, 7.6], "shrunk"), ([9.6, 9.5, 9.7], "stable"),
                           ([12.1, 12.0, 12.2], "expanded"), ([7.4, 7.5, 10.0], "stable")):
        for window in WINDOW_MINUTES:
            points, spends = _comparables(baseline + recent, window=window)
            anti = _quota(points, spends, window=window)["shrinkage"]
            assert anti == _quota(list(reversed(points)), list(reversed(spends)), window=window)["shrinkage"]
            assert (anti["status"], anti["baseline_cycles"], anti["recent_cycles"]) == (status, 8, 3)
            if status == "shrunk":
                assert math.isclose(anti["change_pct"], -25.0) and anti["ratio_upper_95"] < 0.90

    points, spends = _comparables(baseline + [7.5, 7.5])
    supplemental, _ = _comparables([10.0] * 11, limit="supplemental")
    partial = _quota(points + supplemental, spends)["shrinkage"]
    assert partial["status"] == "collecting" and partial["total_cycles"] == 10
    second = points[-1]
    reset = datetime.fromisoformat(second["resets_at"])
    at = datetime.fromisoformat(second["observed_at"])
    fragment = [_observation(at + timedelta(minutes=1), 5, reset), _observation(at + timedelta(minutes=2), 22, reset)]
    distinct = _quota(points + fragment, spends + [_spend(at + timedelta(minutes=2), 1.7)])["shrinkage"]
    assert distinct["status"] == "collecting" and distinct["total_cycles"] == 10


def _cx(at, kind, event_type="event_msg", **payload):
    return {"type": event_type, "timestamp": at.isoformat(), "payload": {"type": kind, **payload}}


def _edit(at, call_id):
    return _cx(at, "custom_tool_call", "response_item", name="apply_patch", call_id=call_id,
               input=f"*** Begin Patch\n*** Update File: {PRIVATE['file']}\n+{PRIVATE['patch']}\n*** End Patch")


def _cx_result(at, call_id, output):
    return _cx(at, "custom_tool_call_output", "response_item", call_id=call_id, output=output)


def _wrapped_edit(at, call_id):
    patch_text = _edit(at, call_id)["payload"]["input"]
    script = "const patch = " + chr(96) + patch_text + chr(96) + ";\nawait tools.apply_patch(patch);"
    return _cx(at, "custom_tool_call", "response_item", name="exec", call_id=call_id, input=script)


def _cx_start(at, turn_id):
    return (
        _cx(at, "task_started", turn_id=turn_id, context_tokens=23_000, model_context_window=400_000),
        _cx(at, "turn_context", "turn_context", turn_id=turn_id, model="gpt-6.2-sol", effort="max"),
        _cx(at, "user_message", turn_id=turn_id, message=PRIVATE["prompt"]),
    )


def test_codex_incremental_turns_and_backfill():
    at = lambda seconds: NOW + timedelta(seconds=seconds)
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        log = root / "sessions" / "p1.jsonl"
        _append_rows(
            log, *_cx_start(at(0), "first"), _edit(at(1), PRIVATE["call"]),
            _cx_result(at(2), PRIVATE["call"], [{"type": "input_text", "text": "Process exited with code 1"}]),
        )
        first = index_codex_incremental(root, {})
        assert first["turn_records"] == []
        active, = first["cursors"].values()
        assert active["active_turn"]["tool_calls_failed"] == 1
        _assert_private(json.dumps(first))

        _append_rows(
            log, _wrapped_edit(at(11), "second"), _cx_result(at(62), "second", {"exit_code": 0}),
            _wrapped_edit(at(63), "second"),
            _edit(at(80), "third"), _cx_result(at(81), "third", "Done"),
            _token_event(at(82), _usage_counts(1000, 0, 100, 60)),
            _cx(at(83), "compacted", "compacted", context_tokens=23_000, payload_text=PRIVATE["prose"]),
            _cx(at(84), "task_complete", turn_id="first", time_to_first_token_ms=400, duration_ms=84_000),
            *_cx_start(at(90), "permission"), _edit(at(91), "perm"),
            _cx_result(at(92), "perm", "Sandbox denied: operation not permitted"),
            _cx(at(93), "task_complete", turn_id="permission"),
            *_cx_start(at(94), "user"), _cx(at(95), "turn_aborted", turn_id="user", reason="user_cancel"),
            *_cx_start(at(96), "fault"), _cx(at(97), "turn_aborted", turn_id="fault", reason="stream_disconnected"),
            *_cx_start(at(98), "rate"), _cx(at(98), "http_429"),
            _cx(at(99), "turn_aborted", turn_id="rate", reason="stream_disconnected"),
            *_cx_start(at(100), "implicit"), _cx(at(101), "agent_reasoning", text=PRIVATE["thinking"]),
            _cx(at(102), "turn_context", "turn_context", turn_id="next", model="gpt-6.2-sol", effort="max"),
            _cx(at(103), "task_complete", turn_id="next"),
        )
        later = index_codex_incremental(root, first["cursors"])
        main, permission, cancel, abort, rate, implicit, following = later["turn_records"]
        assert (main["tool_calls_total"], main["tool_calls_decidable"], main["tool_calls_failed"]) == (3, 3, 1)
        assert (main["tool_retries"], main["edit_repeat_3plus"], main["edit_rewrite_after_fail"]) == (1, 1, 1)
        assert main["context_tokens"] == 23_000 and main["premature_compacted"]
        assert (main["reasoning_tokens"], main["billable_output_tokens"], main["success_tool_steps"]) == (60, 100, 2)
        assert (main["ttft_ms"], main["duration_ms"], main["long_stall_count"]) == (400, 84_000, 1)
        assert permission["excluded_perm_denied"] and permission["tool_calls_failed"] == 0
        assert cancel["user_aborted"] and not cancel["abnormal_aborted"]
        assert abort["abnormal_aborted"] and not abort["user_aborted"]
        assert rate["excluded_rate_limited"] and rate["abnormal_aborted"]
        assert implicit["duration_ms"] == 1000 and following["duration_ms"] == 1000
        _assert_private(json.dumps(later))
        assert index_codex_incremental(root, later["cursors"])["turn_records"] == []

        legacy = {key: {name: value for name, value in cursor.items() if name not in ("turn_checkpoint", "active_turn")}
                  for key, cursor in later["cursors"].items()}
        replay = index_codex_incremental(root, legacy)
        assert replay["usage_events"] == [] and replay["turn_records"] == later["turn_records"]
        assert index_codex_incremental(root, replay["cursors"])["turn_records"] == []


def test_codex_retry_time_and_call_bounds():
    at = lambda seconds: NOW + timedelta(seconds=seconds)

    def command(second, call_id, cmd):
        return _cx(at(second), "function_call", "response_item", name="functions.exec_command", call_id=call_id,
                   arguments=json.dumps({"cmd": cmd, "cwd": "C:\\local", "yield_time_ms": second}))

    def result(second, call_id, error):
        return _cx(at(second), "function_call_output", "response_item", call_id=call_id, output=error)

    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        log = root / "sessions" / "p1.jsonl"
        _append_rows(
            log, *_cx_start(at(0), "time"), command(1, "a", PRIVATE["command"]), result(2, "a", "traceback"),
            command(123, "b", PRIVATE["command"]), result(124, "b", "Exit code: 1"),
            command(125, "c", "another one"), command(126, "d", "another two"), command(127, "e", "another three"),
            command(128, "f", PRIVATE["command"]), result(129, "f", "Exit code: 1"),
            command(130, "g", "another"), command(131, "h", "yet another"), command(249, "i", PRIVATE["command"]),
            result(250, "i", {"error": {"code": "tool_unavailable"}}), _cx(at(251), "task_complete", turn_id="time"),
            *_cx_start(at(252), "parallel"), command(253, "j", PRIVATE["command"]),
            command(254, "k", "alt one"), command(255, "l", "alt two"), command(256, "m", "alt three"),
            result(257, "j", "Exit code: 1"), command(258, "n", PRIVATE["command"]),
            result(259, "n", "Exit code: 0"), _cx(at(260), "task_complete", turn_id="parallel"),
        )
        row, parallel = index_codex_incremental(root, {})["turn_records"]
        assert row["tool_retries"] == 1 and row["tool_calls_failed"] == 3
        assert row["excluded_tool_unavailable"] and row["tool_calls_unknown"] == 6
        assert parallel["tool_retries"] == 1


def _ag(at, kind, **fields):
    return {"type": kind, "created_at": at.isoformat(), **fields}


def test_agy_turn_pairing_thinking_and_latency():
    at = lambda seconds: NOW + timedelta(seconds=seconds)
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        log = _agy_transcript(root)
        edit = {"name": "edit_file", "args": {"FilePath": PRIVATE["file"], "Replacement": PRIVATE["patch"]}}
        cmd = {"name": "run_command", "args": {"CommandLine": PRIVATE["command"]}}
        _append_rows(
            log, _ag(at(0), "USER_INPUT", step_index=0, context_tokens=24_000, content=PRIVATE["prompt"]),
            _planner(at(2), step_index=1, tool_calls=[cmd, cmd], thinking=PRIVATE["thinking"],
                     content=PRIVATE["prose"], truncated_fields=["thinking"]),
            _ag(at(25), "GENERIC", step_index=2, status="ERROR", error={"message": "failed", "key": PRIVATE["secret"]}),
            _ag(at(26), "GENERIC", step_index=3, status="DONE", content=PRIVATE["prose"]),
            _planner(at(27), step_index=4, tool_calls=[edit]),
        )
        first = index_agy_incremental(root, {})
        assert first["turn_records"] == []
        _assert_private(json.dumps(first))
        _append_rows(
            log, _ag(at(51), "GENERIC", step_index=5, status="ERROR", error="failed"),
            _planner(at(53), step_index=6, tool_calls=[edit]),
            _ag(at(54), "GENERIC", step_index=7, status="DONE", content="updated"),
            _planner(at(72), step_index=8, tool_calls=[edit]),
            _ag(at(73), "GENERIC", step_index=9, status="DONE", content="updated"),
            _ag(at(74), "CHECKPOINT", step_index=10, context_tokens=24_000, content=PRIVATE["prose"]),
            _planner(at(75), status="DONE", content=PRIVATE["prose"], thinking=PRIVATE["thinking"],
                     truncated_fields=["thinking"]),
            _ag(at(80), "USER_INPUT", content=PRIVATE["prompt"]),
            _planner(at(81), tool_calls=[{**cmd, "call_id": "one"}, {**cmd, "call_id": "two"}]),
            _planner(at(81.5), status="DONE"),
            _ag(at(82), "GENERIC", call_id="one", status="DONE", content="success"),
            _ag(at(83), "GENERIC", status="ERROR", error="failed"),
            _planner(at(84), status="DONE", content=PRIVATE["prose"], thinking=PRIVATE["thinking"]),
            _ag(at(85), "USER_INPUT", context_tokens=23_000, content=PRIVATE["prompt"]),
            _ag(at(86), "CHECKPOINT", compacted=True, context_tokens=23_000),
            _ag(at(87), "ERROR_MESSAGE", error={"code": 429, "message": "quota", "secret": PRIVATE["secret"]}),
            _ag(at(88), "USER_INPUT", content=PRIVATE["prompt"]),
            _ag(at(89), "ERROR_MESSAGE", error="server disconnected"),
        )
        result = index_agy_incremental(root, first["cursors"])
        edited, visible, quota, failed = result["turn_records"]
        assert (edited["tool_calls_total"], edited["tool_calls_decidable"], edited["tool_calls_unknown"]) == (5, 3, 2)
        assert (edited["tool_calls_failed"], edited["tool_retries"], edited["edit_repeat_3plus"]) == (1, 1, 1)
        assert edited["ttft_ms"] == 2000 and edited["duration_ms"] == 75_000 and edited["long_stall_count"] == 1
        assert not edited["thinking_observable"] and not edited["premature_compacted"]
        assert visible["tool_calls_decidable"] == 1 and visible["tool_calls_unknown"] == 1
        assert visible["thinking_observable"] and visible["thinking_chars"] == len(PRIVATE["thinking"])
        assert visible["visible_chars"] == len(PRIVATE["prose"])
        assert quota["premature_compacted"] and quota["excluded_rate_limited"] and not quota["abnormal_aborted"]
        assert failed["abnormal_aborted"] and not failed["excluded_rate_limited"]
        cognition = evaluate_passive_cognition([edited, visible], "antigravity", at(90))
        thinking = cognition["signals"][2]
        assert thinking["coverage_pct"] == 50 and thinking["recent_value"] > 0
        _assert_private(json.dumps(result))
        assert index_agy_incremental(root, result["cursors"])["turn_records"] == []


def _cohort(now, baseline=85, recent=30, *, bad=True, provider="codex"):
    model = "gpt-6.2-sol" if provider == "codex" else "gemini-4-neon-xhigh"
    effort = "max" if provider == "codex" else "xhigh"
    records = []
    for phase, count, days, sessions in (("base", baseline, 20, 10), ("recent", recent, 2, 3)):
        harmful = bad and phase == "recent"
        for index in range(count):
            end = now - timedelta(days=days, minutes=count - index)
            records.append({
                "turn_key": make_event_key("test_turn", provider, phase, index), "provider": provider, "role": "main_chat",
                "session_id": make_event_key("test_session", provider, phase, index % sessions), "model": model,
                "base_model": model, "effort": effort, "started_at": (end - timedelta(seconds=10)).isoformat(),
                "ended_at": end.isoformat(), "context_tokens": 25_000,
                "tool_calls_total": 7, "tool_calls_decidable": 7, "tool_calls_failed": 4 if harmful else 0,
                "tool_retries": 2 if harmful else 0, "edit_calls_total": 3, "edit_repeat_3plus": 2 if harmful else 0,
                "reasoning_tokens": 60, "billable_output_tokens": 100, "ttft_ms": 500, "success_tool_steps": 2,
                "thinking_observable": True, "thinking_chars": 60, "visible_chars": 40,
            })
    return records


def test_passive_mad_ewma_freeze_and_exclusions():
    turns = _cohort(NOW)
    result = evaluate_passive_cognition(list(reversed(turns)), "codex", NOW)
    assert result["status"] == "behavior_anomaly" and result["baseline_frozen"] is True
    assert (result["baseline_turns"], result["baseline_sessions"], result["recent_turns"], result["recent_sessions"]) == (85, 10, 30, 3)
    assert result["difficulty_matched"]
    assert [signal["label"] for signal in result["signals"]] == LABELS
    tool, edit, thinking, _, _ = result["signals"]
    assert tool["short_value"] == "43%" and tool["breached_streak"] == edit["breached_streak"] == 3
    assert math.isclose(tool["latest_z"], (6 / 7) / 0.02)
    assert math.isclose(tool["latest_ewma"], tool["latest_z"] * (1 - 0.8**3))
    assert thinking["reasoning_per_successful_tool_median"] == 30

    future = NOW + timedelta(days=40)
    after_window = evaluate_passive_cognition(_cohort(future, baseline=0), "codex", future,
                                               frozen_baseline=result["baseline_stats"])
    assert after_window["baseline_turns"] == 85 and after_window["status"] == "behavior_anomaly"
    assert after_window["baseline_frozen"]

    clean = _cohort(NOW, bad=False)
    noisy = [dict(row, excluded_perm_denied=i % 4 == 0, excluded_rate_limited=i % 4 == 1,
                  excluded_tool_unavailable=i % 4 == 2, user_aborted=i % 4 == 3)
             for i, row in enumerate(turns[-30:])]
    filtered = evaluate_passive_cognition(clean + noisy, "codex", NOW)
    assert filtered["status"] == "healthy" and not filtered["baseline_frozen"]
    assert filtered["excluded_counts"] == {"permission_denied": 8, "rate_limited": 8, "tool_unavailable": 7, "user_aborted": 7}
    assert filtered["recent_turns"] == 30

    insufficient = evaluate_passive_cognition(_cohort(NOW, baseline=79), "codex", NOW)
    assert insufficient["status"] == "collecting" and not insufficient["baseline_ready"]
    assert all(signal["short_value"] != "待采样" for signal in insufficient["signals"])

    helper = {**turns[-1], "ended_at": NOW.isoformat(), "model": "gpt-6-luna", "role": "helper_agent"}
    assert evaluate_passive_cognition(turns + [helper], "codex", NOW)["status"] == "behavior_anomaly"
    new_model = {**helper, "role": "main_chat"}
    changed = evaluate_passive_cognition(turns + [new_model], "codex", NOW)
    assert changed["model"] == "gpt-6-luna" and changed["recent_turns"] == 1 and changed["status"] == "collecting"

    for row in clean[-10:]:
        row["reasoning_tokens"] = 10
    watch = evaluate_passive_cognition(clean, "codex", NOW)
    assert watch["status"] == "watch" and watch["signals"][2]["latest_z"] > 2.5


def test_passive_context_matching_and_coverage():
    turns = _cohort(NOW)
    for index, row in enumerate(turns):
        if index >= 60:
            row.update(context_tokens=150_000, tool_calls_failed=4, tool_retries=2, edit_repeat_3plus=2)
    matched = evaluate_passive_cognition(turns, "codex", NOW)
    assert matched["difficulty_matched"] and matched["status"] == "healthy"
    assert matched["signals"][0]["latest_z"] == 0
    for row in turns[-30:]:
        row.update(context_tokens=60_000, tool_calls_decidable=3, tool_calls_unknown=4)
    sparse = evaluate_passive_cognition(turns, "codex", NOW)
    assert not sparse["difficulty_matched"] and sparse["status"] != "behavior_anomaly"
    assert sparse["signals"][0]["latest_z"] is None and sparse["signals"][0]["coverage_pct"] < 70


def _test_app(root):
    app = create_app(db_path=root / "test.db", start_scheduler=False)
    scheduler = app.state.scheduler
    scheduler.codex_dir = root / "codex"
    scheduler.agy_dir = root / "agy"
    scheduler.bridge_json_path = root / ".netpulse-bridge" / "dual_telemetry_latest.json"
    return app


def test_scheduler_toggle_and_manual_probes():
    loops = {
        "_latency_loop": "execute_latency",
        "_ip_loop": "execute_ip_quality",
        "_dns_loop": "execute_dns_leak",
        "_gpt_degrade_loop": "execute_gpt_degrade",
        "_agy_degrade_loop": "execute_agy_degrade",
        "_speed_loop": "execute_speedtest",
    }

    async def check(root):
        assert MonitorConfig().background_network_probes_enabled is False
        app = _test_app(root)
        scheduler = app.state.scheduler
        async with app.router.lifespan_context(app):
            assert scheduler._tasks == []
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test", trust_env=False) as client:
                initial = (await client.get("/api/config")).raise_for_status().json()
                assert initial["background_network_probes_enabled"] is False
                for master, background in ((True, False), (False, True), (True, True)):
                    cfg = {"auto_monitor_enabled": master, "background_network_probes_enabled": background,
                           "auto_speedtest_enabled": True}
                    saved = (await client.put("/api/config", json=cfg)).raise_for_status().json()
                    assert saved["background_network_probes_enabled"] is background
                    status = (await client.get("/api/status")).raise_for_status().json()
                    assert status["background_network_probes_enabled"] is background
                    for loop, probe in loops.items():
                        with (patch.object(scheduler, "_stop_event") as stop,
                              patch.object(scheduler, "_sleep_or_wake", new_callable=AsyncMock),
                              patch("netpulse.scheduler.asyncio.sleep", new_callable=AsyncMock),
                              patch.object(scheduler, probe, new_callable=AsyncMock) as execute):
                            stop.is_set.side_effect = (False, False, True) if loop == "_speed_loop" else (False, True)
                            await getattr(scheduler, loop)()
                            assert execute.await_count == int(master and background), loop
                await client.put("/api/config", json={"background_network_probes_enabled": False,
                                                      "auto_monitor_enabled": False})
                with (patch.object(scheduler, "_stop_event") as stop,
                      patch("netpulse.scheduler.asyncio.sleep", new_callable=AsyncMock) as delay):
                    stop.is_set.side_effect = (False, True)
                    await scheduler._dual_telemetry_loop()
                    assert delay.await_args_list == [call(1), call(SYNC_INTERVAL_SEC)]
                assert scheduler.bridge_json_path.is_file()
                with patch.object(scheduler, "execute_latency", new_callable=AsyncMock) as manual:
                    manual.return_value = {"manual": True}
                    reply = (await client.post("/api/run/latency")).raise_for_status().json()
                    assert reply == {"manual": True}
                    manual.assert_awaited_once()
                assert (await app.state.db.load_config()).background_network_probes_enabled is False

    with tempfile.TemporaryDirectory() as folder:
        asyncio.run(check(Path(folder)))


async def _get_summary_and_sse(app):
    """Close the in-process event stream after its first real update frame."""
    connected = asyncio.Event()

    async def one_update(scope, receive, send):
        finished = False

        async def send_frame(message):
            nonlocal finished
            if finished:
                return
            content = message.get("body", b"")
            if b"event: dual_monitor_update\n" in content:
                message = {**message, "more_body": False}
                finished = True
            await send(message)
            if b"event: hello\n" in content:
                connected.set()

        await app(scope, receive, send_frame if scope["path"] == "/api/stream" else send)

    transport = httpx.ASGITransport(app=one_update)
    async with httpx.AsyncClient(transport=transport, base_url="http://test", trust_env=False) as client:
        stream = asyncio.create_task(client.get("/api/stream"))
        try:
            await asyncio.wait_for(connected.wait(), 5)
            public = (await client.get("/api/dual-monitor/summary")).raise_for_status().json()
            wire = (await asyncio.wait_for(stream, 5)).raise_for_status().text
        finally:
            if not stream.done():
                stream.cancel()
                await asyncio.gather(stream, return_exceptions=True)
    event = next(frame for frame in wire.split("\n\n") if frame.startswith("event: dual_monitor_update\n"))
    bridge = app.state.scheduler.bridge_json_path.read_text(encoding="utf-8")
    update = json.loads(event.splitlines()[1].removeprefix("data: "))
    assert public == update == json.loads(bridge)
    _assert_private(json.dumps(public), wire, bridge)
    return public


def test_api_sse_bridge_freeze_and_privacy():
    async def check(root):
        now = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=1)
        app = _test_app(root)
        scheduler = app.state.scheduler
        codex_log = scheduler.codex_dir / "sessions" / (PRIVATE["file"] + ".jsonl")
        complete = now - timedelta(seconds=5)
        _append_rows(
            codex_log, *_cx_start(now - timedelta(minutes=3), PRIVATE["prompt"]),
            _edit(now - timedelta(minutes=2), PRIVATE["call"]),
            _cx_result(now - timedelta(minutes=2), PRIVATE["call"], "Exit code: 1"),
        )
        (scheduler.codex_dir / "auth.json").write_text(json.dumps({
            "OPENAI_API_KEY": PRIVATE["secret"], "tokens": {"access_token": PRIVATE["secret"]},
        }), encoding="utf-8")
        quota_log = scheduler.codex_dir / "sessions" / "waterline.jsonl"
        _append_rows(quota_log, _cx(now - timedelta(minutes=31), "session_meta", "session_meta", model="gpt-6.2-sol"))
        for index in range(4):
            at = now - timedelta(minutes=30 - index * 10)
            rate = {
                "limit_id": "codex", "plan_type": "plus", "primary": {
                    "window_minutes": 300, "used_percent": 20 + index * 5,
                    "resets_at": int((now + timedelta(hours=4)).timestamp()),
                },
            }
            _append_rows(quota_log, _token_event(at, _usage_counts(0, 0, index * 50_000, 0), rate_limits=rate))

        _append_rows(
            _agy_transcript(scheduler.agy_dir),
            _ag(complete - timedelta(seconds=2), "USER_INPUT", content=PRIVATE["prompt"]),
            _planner(complete, thinking=PRIVATE["thinking"], content=PRIVATE["prose"]),
        )
        async with app.router.lifespan_context(app):
            db = app.state.db
            seeded = _cohort(now, recent=29)
            revision, changed = await db.commit_telemetry_batch([], [], [], turn_records=seeded)
            assert changed and (await db.commit_telemetry_batch([], [], [], turn_records=seeded)) == (revision, False)
            await db.save_gpt_degrade_check({"pow_tier": "good", "pow_difficulty_hex": "061a80"})
            await db.save_agy_degrade_check({"google_country": "United States", "google_captcha": True})
            initial = await _get_summary_and_sse(app)
            assert initial["codex"]["passive"]["status"] == "collecting"
            assert initial["codex"]["quota"]["5h"]["burn_pct_per_hour"] == 30.0
            assert initial["codex"]["quota"]["5h"]["eta_minutes"] == 130.0
            assert initial["codex"]["quota"]["5h"]["shrinkage"]["status"] == "collecting"
            assert all(window["shrinkage"]["status"] == "collecting" for window in initial["antigravity"]["quota"].values())
            assert "PoW good" in initial["codex"]["verdict"]["expert_summary"]
            assert "Google 归属 United States" in initial["antigravity"]["verdict"]["expert_summary"]
            cursors = await db.get_telemetry_cursors("codex")
            assert any(state.get("active_turn", {}).get("tool_calls_failed") == 1 for state in cursors.values())
            _assert_private(json.dumps(cursors))

        _append_rows(
            codex_log, _edit(complete - timedelta(seconds=4), "retry"),
            _cx_result(complete - timedelta(seconds=3), "retry", "Exit code: 1"),
            _edit(complete - timedelta(seconds=2), "third"),
            _cx_result(complete - timedelta(seconds=1), "third", "Exit code: 0"),
            _cx(complete, "task_complete", turn_id=PRIVATE["prompt"]),
        )
        app = _test_app(root)
        async with app.router.lifespan_context(app):
            updated = await _get_summary_and_sse(app)
            assert updated["revision"] > initial["revision"]
            for provider in ("codex", "antigravity"):
                assert [signal["label"] for signal in updated[provider]["passive"]["signals"]] == LABELS
                assert updated[provider]["verdict"]["headline"] and updated[provider]["verdict"]["action_hint"]
            assert updated["codex"]["verdict"]["tone"] == "bad"
            assert updated["codex"]["passive"]["status"] == "behavior_anomaly"
            assert updated["codex"]["passive"]["baseline_frozen"]
            actual = await app.state.db.get_turn_telemetry("codex")
            assert len(actual) == 115 and actual[-1]["tool_retries"] == 2 and actual[-1]["edit_repeat_3plus"] == 1
            key = passive_group_key("codex", "gpt-6.2-sol", "max")
            saved = await app.state.db.get_cognition_baseline(key)
            assert saved["frozen"] and saved["frozen_at"] and saved["baseline_json"]["turns"] == 85

        app = _test_app(root)
        async with app.router.lifespan_context(app):
            reloaded = await _get_summary_and_sse(app)
            assert reloaded["codex"]["passive"]["baseline_frozen"]
            assert reloaded["codex"]["verdict"]["tone"] == "bad"
            assert await app.state.db.get_cognition_baseline(key) == saved
        db_path = root / "test.db"
        with closing(sqlite3.connect(db_path)) as db:
            dump = "\n".join(db.iterdump())
        _assert_private(dump, db_path.read_bytes().decode("latin1"))

    with tempfile.TemporaryDirectory() as folder:
        asyncio.run(check(Path(folder)))


def run_p1_tests():
    cases = (
        test_codex_auto_diff_and_boundaries, test_codex_burn_rate_and_eta, test_codex_bootstrap_pool_shrinkage,
        test_codex_incremental_turns_and_backfill, test_codex_retry_time_and_call_bounds,
        test_agy_turn_pairing_thinking_and_latency, test_passive_mad_ewma_freeze_and_exclusions,
        test_passive_context_matching_and_coverage, test_scheduler_toggle_and_manual_probes,
        test_api_sse_bridge_freeze_and_privacy,
    )
    with (patch("netpulse.db.detect_windows_system_proxy", return_value={"enabled": False, "proxy_url": ""}),
          patch.object(httpx.AsyncHTTPTransport, "handle_async_request", side_effect=AssertionError("Outbound HTTP"))):
        for case in cases:
            case()
    print(f"ALL DUAL MONITOR P1 TESTS PASSED ({len(cases)} tests)")


if __name__ == "__main__":
    run_p1_tests()
