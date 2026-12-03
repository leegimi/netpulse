"""In-process acceptance tests for the dual-monitor quota and data bridge."""

import asyncio
import json
import math
import os
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import httpx

from netpulse.app import create_app
from netpulse.db import Database
from netpulse.dual_monitor import write_bridge_json_atomic
from netpulse.quota.engine import build_codex_live_summary, compute_agy_live_quota, parse_agy_usage_text
from netpulse.quota.pricing import compute_codex_cost, get_model_api_rates
from netpulse.telemetry.agy import index_agy_incremental
from netpulse.telemetry.codex import index_codex_incremental
from netpulse.telemetry.tail import read_incremental_jsonl_lines


def _append_rows(path, *rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        for row in rows:
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")


def _codex_context(at, model="gpt-6.2-sol", effort="max"):
    return {"type": "turn_context", "timestamp": at.isoformat(), "payload": {"model": model, "effort": effort}}


def _usage_counts(input_tokens, cached, output, reasoning):
    return {
        "input_tokens": input_tokens, "cached_input_tokens": cached, "output_tokens": output,
        "reasoning_output_tokens": reasoning,
    }


def _token_event(at, total=None, last=None, *, includes_reasoning=True, rate_limits=None):
    return {
        "type": "event_msg", "timestamp": at.isoformat(),
        "payload": {
            "type": "token_count", "rate_limits": rate_limits,
            "info": {"total_token_usage": total, "last_token_usage": last,
                     "last_usage_includes_reasoning": includes_reasoning},
        },
    }


def _planner(at, input_tokens=0, output_tokens=0, **fields):
    return {"type": "PLANNER_RESPONSE", "created_at": at.isoformat(), "model": "gemini-4-neon-xhigh",
            "input_tokens": input_tokens, "output_tokens": output_tokens, **fields}


def _agy_transcript(root):
    return root / "brain" / "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa" / ".system_generated" / "logs" / "transcript.jsonl"


def test_pricing_reference_and_cliff():
    short = compute_codex_cost("gpt-6.2-sol", 200, 800, 100)
    assert math.isclose(short["api_usd"], 0.00148, abs_tol=1e-12)
    assert math.isclose(short["codex_credits"], 0.037, abs_tol=1e-12)
    assert not short["long_context_applied"]
    assert not compute_codex_cost("gpt-6.2-sol", 72_000, 200_000, 1_000)["long_context_applied"]
    long = compute_codex_cost("gpt-6.2-sol", 80_000, 200_000, 1_000, request_total_input=280_000)
    assert long["long_context_applied"]
    assert math.isclose(long["api_usd"], 0.375, abs_tol=1e-12)
    assert math.isclose(long["codex_credits"], 9.375, abs_tol=1e-12)
    assert get_model_api_rates("gemini-3.8-flash", datetime(2026, 12, 15, tzinfo=timezone.utc))[:3] == (0.75, 0.075, 3.75)
    assert get_model_api_rates("gemini-3.8-flash", datetime(2027, 1, 2, tzinfo=timezone.utc))[:3] == (1.50, 0.15, 7.50)


def test_codex_incremental_ledger():
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        now = datetime.now(timezone.utc) - timedelta(minutes=1)
        log = root / "sessions" / "rollout-main.jsonl"
        _append_rows(log, _codex_context(now), _token_event(now, _usage_counts(1000, 800, 100, 60)))
        initial = index_codex_incremental(root, {})
        first, = initial["usage_events"]
        assert first["output_tokens"] == 100 and first["reasoning_tokens"] == 60
        assert first["uncached_input"] == 200 and first["cached_input"] == 800 and first["effort"] == "max"
        assert math.isclose(first["api_usd"], 0.00148, abs_tol=1e-12)
        assert math.isclose(first["codex_credits"], 0.037, abs_tol=1e-12)

        _append_rows(
            log,
            _token_event(now + timedelta(seconds=1), _usage_counts(1500, 1100, 100, 60)),
            _token_event(now + timedelta(seconds=2), _usage_counts(90, 20, 10, 2), _usage_counts(60, 10, 10, 2)),
            _token_event(now + timedelta(seconds=3), last=_usage_counts(15, 0, 4, 7), includes_reasoning=False),
        )
        guardian = root / "sessions" / "rollout-review.jsonl"
        _append_rows(guardian, _codex_context(now, "codex-auto-review", "low"),
                     _token_event(now, _usage_counts(300, 150, 20, 0)))
        update = index_codex_incremental(root, initial["cursors"])
        billable = [row for row in update["usage_events"] if row["is_billable"]]
        pure_input, after_reset, last_only = billable
        assert (pure_input["uncached_input"], pure_input["cached_input"], pure_input["output_tokens"]) == (200, 300, 0)
        assert math.isclose(pure_input["api_usd"], 0.00043, abs_tol=1e-12)
        assert math.isclose(pure_input["codex_credits"], 0.01075, abs_tol=1e-12)
        assert (after_reset["uncached_input"], after_reset["cached_input"], after_reset["output_tokens"]) == (50, 10, 10)
        assert math.isclose(after_reset["api_usd"], 0.000201, abs_tol=1e-12)
        assert last_only["output_tokens"] == 11
        assert any(state.get("segment_index") == 1 for state in update["cursors"].values())

        free, = [row for row in update["usage_events"] if not row["is_billable"]]
        assert free["role"] == "background_guardian" and free["api_usd"] == free["codex_credits"] == 0.0
        total = build_codex_live_summary([first, *update["usage_events"]], [])["windows"]["all"]
        assert total["free_review_turns"] == 1 and total["free_review_tokens"] == 320
        assert math.isclose(total["api_usd"], sum(row["api_usd"] for row in [first, *billable]), abs_tol=1e-12)
        assert math.isclose(total["codex_credits"], sum(row["codex_credits"] for row in [first, *billable]), abs_tol=1e-12)
        assert index_codex_incremental(root, initial["cursors"] | update["cursors"])["usage_events"] == []


def test_agy_error_payload():
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        _append_rows(_agy_transcript(root), {
            "type": "ERROR_MESSAGE", "created_at": datetime.now(timezone.utc).isoformat(),
            "error": {"message": "429 quota exhausted", "detail": "SENTINEL_ERROR_PROSE"}, "status": "ERROR",
        })
        result = index_agy_incremental(root, {})
        error, = result["error_events"]
        assert error["kind"] == "quota_or_429" and error["status"] == "ERROR"
        assert "SENTINEL_ERROR_PROSE" not in json.dumps(result)


def test_partial_line_and_file_rotation():
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "sample.jsonl"
        path.write_bytes(b'{"one":1}\n{"two":')
        lines, first = read_incremental_jsonl_lines(path, None)
        assert lines == [(0, 10, '{"one":1}')]
        assert first["byte_offset"] == 10
        assert read_incremental_jsonl_lines(path, first)[0] == []
        with path.open("ab") as stream:
            stream.write(b"2}\n")
        lines, complete = read_incremental_jsonl_lines(path, first)
        assert lines == [(10, 20, '{"two":2}')]

        path.write_bytes(b"{}\n")
        lines, truncated = read_incremental_jsonl_lines(path, complete)
        assert truncated["was_reset"] and lines == [(0, 3, "{}")]
        replacement = path.with_name("replacement.jsonl")
        replacement.write_bytes(b'{"replace":1}\n')
        os.replace(replacement, path)
        lines, replaced = read_incremental_jsonl_lines(path, truncated)
        assert replaced["was_reset"] and lines == [(0, 14, '{"replace":1}')]


def test_agy_live_anchor_math():
    anchor_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    now = anchor_at + timedelta(minutes=4)
    snapshots = [{"id": 1, "window_type": "5h", "ts": anchor_at.isoformat(),
                  "remaining_pct": 60.0, "minutes_to_reset": 50}]
    before = [{"provider": "antigravity", "role": "main_chat", "base_model": "gemini-4-neon", "effort": "xhigh",
               "ts": (anchor_at - timedelta(seconds=offset)).isoformat(), "api_usd": 0.20}
              for offset in (0, 1, 2)]
    with_new = [*before, {**before[0], "ts": (anchor_at + timedelta(seconds=1)).isoformat(), "api_usd": 0.60}]
    analysis = {"summary": {"avg_5h_full_usd": 24.0}}
    initial = compute_agy_live_quota("5h", snapshots, before, analysis, now_utc=now)
    updated = compute_agy_live_quota("5h", snapshots, with_new, analysis, now_utc=now)
    assert initial["estimated_used_pct"] == 40.0 and initial["source"] == "cloud_anchor"
    for key, expected in (("post_anchor_usd", 0.6), ("estimated_used_pct", 42.5),
                          ("estimated_remaining_pct", 57.5), ("estimated_used_usd", 10.2)):
        assert math.isclose(updated[key], expected, abs_tol=1e-12)
    assert updated["source"] == "local_plus_cloud_anchor" and updated["estimated_turns_left"] == 69
    expired = compute_agy_live_quota("5h", snapshots, with_new, analysis, now_utc=now + timedelta(hours=1))
    assert expired["already_reset"] and expired["confidence"] == "stale"


def test_usage_parser():
    english = parse_agy_usage_text("5h: 58% remaining, resets in 2h 15m")
    chinese = parse_agy_usage_text("剩余 42% · 1小时30分后重置")
    weekly = parse_agy_usage_text("weekly: used 12%, resets in 2d 3h")
    assert english == {"window_type": "5h", "remaining_pct": 58.0, "used_pct": 42.0, "minutes_to_reset": 135}
    assert chinese == {"window_type": "5h", "remaining_pct": 42.0, "used_pct": 58.0, "minutes_to_reset": 90}
    assert weekly == {"window_type": "weekly", "remaining_pct": 88.0, "used_pct": 12.0, "minutes_to_reset": 3060}
    assert parse_agy_usage_text("unknown usage data") is None


def test_snapshot_idempotency():
    async def check(root):
        db = Database(root / "test.db")
        await db.init()
        try:
            at = datetime.now(timezone.utc) - timedelta(minutes=2)
            first = {"ts": at.isoformat(), "window_type": "5h", "remaining_pct": 60.0}
            second = {**first, "ts": (at + timedelta(seconds=30)).isoformat()}
            first_id = await db.save_agy_quota_snapshot(first)
            second_id = await db.save_agy_quota_snapshot(second)
            assert first_id != second_id
            assert {row["id"] for row in await db.get_agy_quota_snapshots()} == {first_id, second_id}
            key = "same-submission-key"
            saved_id = await db.save_agy_quota_snapshot({**first, "idempotency_key": key})
            duplicate_id = await db.save_agy_quota_snapshot({**second, "idempotency_key": key, "remaining_pct": 70.0})
            assert saved_id == duplicate_id
            rows = await db.get_agy_quota_snapshots()
            assert len(rows) == 3
            assert next(row for row in rows if row["id"] == saved_id)["remaining_pct"] == 60.0
        finally:
            await db.close()
        await db.init()
        try:
            assert len(await db.get_agy_quota_snapshots()) == 3
        finally:
            await db.close()

    with tempfile.TemporaryDirectory() as folder:
        asyncio.run(check(Path(folder)))


def test_bridge_file_atomic_replacement():
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / ".netpulse-bridge" / "dual_telemetry_latest.json"
        write_bridge_json_atomic(path, {"revision": 1})
        replace = os.replace

        def verify_and_replace(source, destination):
            assert Path(source).parent == path.parent
            assert json.loads(Path(source).read_text(encoding="utf-8")) == {"revision": 2}
            assert json.loads(path.read_text(encoding="utf-8")) == {"revision": 1}
            replace(source, destination)

        with patch("netpulse.dual_monitor.os.replace", side_effect=verify_and_replace) as swap:
            write_bridge_json_atomic(path, {"revision": 2})
        swap.assert_called_once()
        assert json.loads(path.read_text(encoding="utf-8")) == {"revision": 2}
        assert list(path.parent.iterdir()) == [path]


def test_api_sse_bridge_and_privacy():
    markers = {
        "prompt": "SENTINEL_PRIVATE_PROMPT", "thinking": "SENTINEL_THINKING_TEXT",
        "prose": "SENTINEL_RESPONSE_PROSE", "secret": "SENTINEL_API_SECRET",
        "tool": "SENTINEL_TOOL_INPUT",
    }

    async def check(root):
        db_path = root / "test.db"
        app = create_app(db_path=db_path, start_scheduler=False)
        scheduler = app.state.scheduler
        scheduler.codex_dir = root / "codex"
        scheduler.agy_dir = root / "agy"
        bridge = root / ".netpulse-bridge" / "dual_telemetry_latest.json"
        scheduler.bridge_json_path = bridge
        at = datetime.now(timezone.utc) - timedelta(minutes=5)
        rate_limits = {
            "limit_id": "codex", "plan_type": "plus",
            "primary": {"window_minutes": 300, "used_percent": 12.5, "resets_at": int((at + timedelta(hours=3)).timestamp())},
            "secondary": {"window_minutes": 10080, "used_percent": 46, "resets_at": int((at + timedelta(days=3)).timestamp())},
        }
        _append_rows(
            scheduler.codex_dir / "sessions" / "rollout.jsonl",
            _codex_context(at),
            {"type": "response_item", "timestamp": at.isoformat(),
             "payload": {"type": "message", "content": markers["prompt"], "thinking": markers["thinking"]}},
            _token_event(at, _usage_counts(1000, 800, 100, 60), rate_limits=rate_limits),
        )
        (scheduler.codex_dir / "auth.json").write_text(json.dumps({
            "OPENAI_API_KEY": markers["secret"], "tokens": {"access_token": markers["secret"]},
        }), encoding="utf-8")
        transcript = _agy_transcript(scheduler.agy_dir)
        _append_rows(transcript, *[
            _planner(at + timedelta(seconds=i), input_tokens=800_000, thinking=markers["thinking"],
                     content=markers["prose"], tool_calls=[{"name": "run_command", "args": markers["tool"]}])
            for i in range(4)
        ])
        _append_rows(transcript, {"type": "ERROR_MESSAGE", "created_at": at.isoformat(),
                                  "error": {"message": "429 quota exhausted", "secret": markers["secret"]}})

        async with app.router.lifespan_context(app):
            assert scheduler._tasks == []
            await app.state.db.save_gpt_degrade_check({"pow_tier": "good", "pow_difficulty_hex": "061a80"})
            await app.state.db.save_agy_degrade_check({"google_country": "United States", "google_captcha": True})
            queue = scheduler.subscribe()
            seen = []

            def verify(public):
                message = queue.get_nowait()
                event_name, data = message.splitlines()[:2]
                assert event_name == "event: dual_monitor_update"
                wire = json.loads(data.removeprefix("data: "))
                file_payload = json.loads(bridge.read_text(encoding="utf-8"))
                assert public == wire == file_payload
                seen.extend((message, bridge.read_text(encoding="utf-8"), json.dumps(public)))

            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test", trust_env=False) as client:
                initial = (await client.get("/api/dual-monitor/summary")).raise_for_status().json()
                verify(initial)
                assert initial["antigravity"]["google_country"] == "United States"
                assert initial["antigravity"]["google_captcha"] is True
                assert initial["codex"]["cognition"]["pow_tier"] == "good"
                assert initial["codex"]["cognition"]["pow_difficulty_hex"] == "061a80"
                assert initial["codex"]["quota"]["5h"]["remaining_pct"] == 87.5
                assert initial["codex"]["quota"]["weekly"]["used_pct"] == 46.0
                assert initial["antigravity"]["cognition"]["quota_errors"] == 1
                assert set(initial["antigravity"]["windows"]) == {"5h", "24h", "7d", "all"}
                assert all(math.isclose(window["api_usd"], 9.6) for window in initial["antigravity"]["windows"].values())
                overview = (await client.get("/api/overview")).raise_for_status().json()
                assert overview["dual_monitor"] == initial

                quota_url = "/api/dual-monitor/agy/sync-quota"
                fallback = (await client.post(quota_url, json={"mode": "auto"})).raise_for_status().json()
                assert fallback["fallback_required"] is True
                invalid = await client.post(quota_url, json={"raw_text": markers["prompt"]})
                assert invalid.status_code == 400
                seen.append(invalid.text)
                invalid_shape = await client.post(quota_url, json={"remaining_pct": markers["prompt"]})
                assert invalid_shape.status_code == 422
                seen.append(invalid_shape.text)

                anchor_request = {"mode": "manual", "remaining_pct": 60.0, "window_type": "5h",
                                  "minutes_to_reset": 200, "idempotency_key": "client-anchor", "note": markers["secret"]}
                anchor_response = (await client.post(quota_url, json=anchor_request)).raise_for_status()
                saved = anchor_response.json()
                verify(saved["summary"])
                seen.append(anchor_response.text)
                assert saved["summary"]["revision"] > initial["revision"]
                assert saved["summary"]["antigravity"]["quota"]["5h"]["estimated_used_pct"] == 40.0
                anchor_dt = datetime.fromisoformat(saved["snapshot"]["ts"])
                duplicate = (await client.post(quota_url, json=anchor_request)).raise_for_status().json()
                assert duplicate["snapshot"] == saved["snapshot"] and duplicate["summary"] == saved["summary"]

                _append_rows(transcript, _planner(max(datetime.now(timezone.utc), anchor_dt + timedelta(microseconds=1)),
                                                  output_tokens=40_000, content=markers["prose"]))
                live = (await client.get("/api/dual-monitor/summary")).raise_for_status().json()
                verify(live)
                quota = live["antigravity"]["quota"]["5h"]
                assert math.isclose(quota["estimated_used_pct"], 42.5, abs_tol=1e-12)
                assert math.isclose(quota["estimated_remaining_pct"], 57.5, abs_tol=1e-12)
                assert math.isclose(quota["estimated_used_usd"], 10.2, abs_tol=1e-12)
                assert quota["estimated_turns_left"] is not None
                assert live["revision"] > saved["summary"]["revision"]

                manual = (await client.post("/api/dual-monitor/sync")).raise_for_status().json()
                verify(manual)
                assert manual == live
                deleted = (await client.delete(f"/api/agy/quota-calibration/{saved['snapshot']['id']}")).raise_for_status().json()
                verify(deleted["dual_monitor"])
                assert deleted["deleted"] and deleted["dual_monitor"]["revision"] > live["revision"]
                assert deleted["dual_monitor"]["antigravity"]["quota"]["5h"]["source"] == "uncalibrated"

                reply = await client.post(quota_url, json={"mode": "manual", "raw_text": "每周: 剩余 42% · 1小时30分后重置"})
                pasted = reply.raise_for_status().json()
                verify(pasted["summary"])
                assert pasted["snapshot"]["window_type"] == "weekly" and pasted["snapshot"]["remaining_pct"] == 42.0

                (scheduler.agy_dir / "usage.txt").write_text("5h: 58% remaining, resets in 2h 15m", encoding="utf-8")
                imported = (await client.post(quota_url, json={"mode": "auto"})).raise_for_status().json()
                verify(imported["summary"])
                reimported = (await client.post(quota_url, json={"mode": "auto"})).raise_for_status().json()
                assert imported["snapshot"] == reimported["snapshot"]
            scheduler.unsubscribe(queue)

        with closing(sqlite3.connect(db_path)) as connection:
            seen.append("\n".join(connection.iterdump()))
        assert all(marker not in surface for marker in markers.values() for surface in seen)

    with tempfile.TemporaryDirectory() as folder:
        with patch("netpulse.db.detect_windows_system_proxy", return_value={"enabled": False, "proxy_url": ""}):
            asyncio.run(check(Path(folder)))


def run_p0_tests():
    cases = (
        test_pricing_reference_and_cliff, test_codex_incremental_ledger, test_agy_error_payload,
        test_partial_line_and_file_rotation, test_agy_live_anchor_math, test_usage_parser,
        test_snapshot_idempotency, test_bridge_file_atomic_replacement, test_api_sse_bridge_and_privacy,
    )
    for case in cases:
        case()
    print(f"ALL DUAL MONITOR P0 TESTS PASSED ({len(cases)} tests)")


if __name__ == "__main__":
    run_p0_tests()
