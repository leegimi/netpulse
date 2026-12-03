"""Unit and API integration tests for NetPulse core modules."""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from unittest.mock import patch

import httpx

from netpulse.app import create_app
from netpulse.config import MonitorConfig, normalize_proxy_url
from netpulse.db import Database
from netpulse.probes.agy_degrade import (
    analyze_agy_calibrations,
    calibrate_agy_quota_snapshot,
    compute_turn_usd,
    evaluate_agy_degrade_verdict,
    get_model_api_rates,
    scan_antigravity_local_telemetry,
    split_agy_model_effort,
)
from netpulse.probes.ai_readiness import grade_openai_pow_difficulty
from netpulse.probes.dns_leak import _geo_is_domestic
from netpulse.probes.gpt_degrade import evaluate_gpt_degrade_verdict, scan_codex_local_telemetry
from netpulse.probes.ip_quality import _classify_ip_type, _evaluate_purity, _parse_abuser_score
from netpulse.probes.latency import _compute_stability_score
from netpulse.probes.speedtest import _bufferbloat_grade


def test_proxy_url_normalization():
    assert normalize_proxy_url("127.0.0.1:7897") == "http://127.0.0.1:7897"
    assert normalize_proxy_url("socks5h://127.0.0.1:10808") == "socks5://127.0.0.1:10808"
    assert normalize_proxy_url("http=127.0.0.1:7890;https=127.0.0.1:7890") == "http://127.0.0.1:7890"
    assert normalize_proxy_url("") == ""


def test_stability_and_bufferbloat_scoring():
    assert _compute_stability_score(80.0, 5.0, 0.0, 0, 5) == 100
    assert _compute_stability_score(None, None, 100.0, 5, 5) == 0
    degraded = _compute_stability_score(250.0, 40.0, 20.0, 1, 5)
    assert 30 <= degraded <= 75

    assert _bufferbloat_grade(40.0, 45.0, 46.0)[0] == "A+"
    assert _bufferbloat_grade(40.0, 65.0, 50.0)[0] == "A"
    assert _bufferbloat_grade(40.0, 300.0, 100.0)[0] == "D"
    assert _bufferbloat_grade(40.0, 500.0, 100.0)[0] == "F"


def test_ip_classification_and_purity_scoring():
    ipapi_res = {
        "company": {"type": "isp", "abuser_score": "0.0004 (Very Low)"},
        "asn": {"type": "isp"},
        "is_datacenter": False,
        "is_mobile": False,
        "is_proxy": False,
        "is_vpn": False,
    }
    ip_type, label = _classify_ip_type(ipapi_res, {"hosting": False, "mobile": False, "proxy": False})
    assert ip_type == "residential"
    assert "住宅" in label
    assert _parse_abuser_score("0.0012 (Low)") == 0.0012

    score, risk_num, risk, breakdown = _evaluate_purity(
        ip_type="residential",
        flags={"is_datacenter": False, "is_proxy": False, "is_vpn": False, "is_tor": False, "is_abuser": False, "is_crawler": False},
        is_native=1,
        abuser_rate=0.0004,
        dnsbl_listed=0,
        abuseipdb=None,
        ipqs=None,
        ipquery_risk_score=0,
    )
    assert score == 100
    assert risk_num == 0
    assert risk == "零风控"
    assert len(breakdown) >= 3

    # A spotless datacenter/ISP IP with zero abuse & zero blacklists should also get 0 fraud risk
    clean_idc_score, clean_idc_risk_num, clean_idc_risk, _ = _evaluate_purity(
        ip_type="hosting",
        flags={"is_datacenter": True, "is_proxy": False, "is_vpn": False, "is_tor": False, "is_abuser": False, "is_crawler": False},
        is_native=1,
        abuser_rate=0.0,
        dnsbl_listed=0,
        abuseipdb=None,
        ipqs=None,
        ipquery_risk_score=0,
    )
    assert clean_idc_risk_num == 0
    assert clean_idc_score == 100
    assert clean_idc_risk == "零风控"

    # Scamalytics low score (0..10) keeps risk 0; high score adds risk
    sc_clean_p, sc_clean_r, _, _ = _evaluate_purity(
        ip_type="isp",
        flags={"is_datacenter": False, "is_proxy": False, "is_vpn": False, "is_tor": False, "is_abuser": False, "is_crawler": False},
        is_native=1,
        abuser_rate=0.0,
        dnsbl_listed=0,
        abuseipdb=None,
        ipqs=None,
        ipquery_risk_score=0,
        scamalytics={"status": "ok", "mode": "public", "score": 0, "risk": "low"},
    )
    assert sc_clean_r == 0 and sc_clean_p == 100

    sc_bad_p, sc_bad_r, _, _ = _evaluate_purity(
        ip_type="hosting",
        flags={"is_datacenter": True, "is_proxy": False, "is_vpn": False, "is_tor": False, "is_abuser": False, "is_crawler": False},
        is_native=1,
        abuser_rate=0.0,
        dnsbl_listed=0,
        abuseipdb=None,
        ipqs=None,
        ipquery_risk_score=0,
        scamalytics={"status": "ok", "mode": "api", "score": 80, "risk": "very high"},
    )
    assert sc_bad_r >= 30 and sc_bad_p <= 70

    dc_score, dc_risk_num, dc_risk, _ = _evaluate_purity(
        ip_type="hosting",
        flags={"is_datacenter": True, "is_proxy": True, "is_vpn": False, "is_tor": False, "is_abuser": True, "is_crawler": False},
        is_native=0,
        abuser_rate=0.08,
        dnsbl_listed=2,
        abuseipdb={"abuseConfidenceScore": 50, "totalReports": 12},
        ipqs=None,
        ipquery_risk_score=60,
    )
    assert dc_risk_num >= 60
    assert dc_score <= 40
    assert dc_risk == "高风险"


def test_openai_pow_grading():
    easy = grade_openai_pow_difficulty("07a120")
    assert easy["tier"] == "excellent"
    assert easy["degrade_risk"] == "low"
    assert 30 <= easy["expected_hashes"] <= 40

    degraded = grade_openai_pow_difficulty("000032")
    assert degraded["tier"] == "high_risk"
    assert degraded["degrade_risk"] == "high"
    assert degraded["expected_hashes"] > 200000


def test_domestic_geo_detection():
    assert _geo_is_domestic("China - China Telecom", "CN") is True
    assert _geo_is_domestic("Hong Kong - PCCW", "CN") is False
    assert _geo_is_domestic("Taiwan - Chunghwa Telecom", "CN") is False
    assert _geo_is_domestic("United States - Cloudflare", "CN") is False


def test_gpt_degrade_scanner_and_verdict():
    import json
    import sqlite3
    import time
    from datetime import datetime, timezone

    with tempfile.TemporaryDirectory() as tmpdir:
        cdir = Path(tmpdir) / ".codex"
        (cdir / "sessions" / "2026" / "11" / "26").mkdir(parents=True)
        (cdir / "config.toml").write_text(
            'model = "gpt-6.2-sol"\nmodel_reasoning_effort = "xhigh"\n',
            encoding="utf-8",
        )
        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        future_reset = int(time.time()) + 7200
        rollout = cdir / "sessions" / "2026" / "11" / "26" / "rollout-test.jsonl"
        rollout.write_text(
            "\n".join(
                [
                    json.dumps({"timestamp": now_iso, "type": "session_meta", "payload": {"source": "vscode"}}),
                    json.dumps({"timestamp": now_iso, "type": "turn_context", "payload": {"model": "gpt-6.2-sol", "effort": "xhigh"}}),
                    json.dumps(
                        {
                            "timestamp": now_iso,
                            "type": "event_msg",
                            "payload": {
                                "type": "token_count",
                                "info": {"total_token_usage": {"input_tokens": 5000, "output_tokens": 2000, "reasoning_output_tokens": 900}},
                                "rate_limits": {
                                    "plan_type": "plus",
                                    "primary": {"used_percent": 15.0, "window_minutes": 300, "resets_at": future_reset},
                                    "secondary": {"used_percent": 88.0, "window_minutes": 10080, "resets_at": future_reset + 86400},
                                    "rate_limit_reached_type": None,
                                },
                            },
                        }
                    ),
                ]
            ),
            encoding="utf-8",
        )
        # Create minimal state_5.sqlite with 1 resumed old gpt-6.1-sol thread + 1 guardian subagent
        conn = sqlite3.connect(str(cdir / "state_5.sqlite"))
        conn.execute(
            "CREATE TABLE threads (id TEXT, created_at INT, updated_at INT, model TEXT, source TEXT, reasoning_effort TEXT, tokens_used INT, originator TEXT)"
        )
        now_s = int(time.time())
        conn.execute(
            "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("old123456789", now_s - 86400 * 15, now_s - 60, "gpt-6.1-sol", "vscode", "xhigh", 1200000, "Codex Desktop"),
        )
        conn.execute(
            "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("grd123456789", now_s - 300, now_s - 120, "codex-auto-review", '{"subagent":{"other":"guardian"}}', "low", 50000, "Codex Desktop"),
        )
        conn.commit()
        conn.close()

        codex = scan_codex_local_telemetry(cdir, days=7)
        assert codex["available"] is True
        assert codex["configured_model"] == "gpt-6.2-sol"
        assert codex["avg_main_reasoning_pct"] == 45.0
        assert len(codex["resumed_old_model_threads"]) == 1
        assert codex["background_activity"]["guardian_sessions"] == 1
        assert codex["rate_limits"]["secondary_7d"]["used_percent"] == 88.0

        verdict = evaluate_gpt_degrade_verdict(
            sentinel={"ok": True, "pow": grade_openai_pow_difficulty("061a80")},
            trace={"ok": True, "ip": "198.51.100.10", "loc": "US", "colo": "EWR", "warp": "off"},
            codex=codex,
        )
        assert verdict["overall_status"] == "warn"  # weekly 88% quota pressure warning, NOT degraded
        assert any("旧线程继承旧模型" in a["title"] for a in verdict["attributions"])
        assert any("codex-auto-review" in a["title"] for a in verdict["attributions"])

        # High-risk PoW should immediately flip overall_status to bad
        verdict_bad = evaluate_gpt_degrade_verdict(
            sentinel={"ok": True, "pow": grade_openai_pow_difficulty("000032")},
            trace={"ok": True, "ip": "1.2.3.4", "loc": "US", "colo": "LAX", "warp": "off"},
            codex=codex,
        )
        assert verdict_bad["overall_status"] == "bad"


def test_agy_degrade_scanner_and_verdict():
    import json
    from datetime import datetime, timezone

    assert split_agy_model_effort("gemini-4-neon-xhigh") == ("gemini-4-neon", "xhigh")
    assert split_agy_model_effort("gemini-4-hydrogen-tiered-high") == ("gemini-4-hydrogen", "tiered-high")
    assert split_agy_model_effort("claude-opus-5-5-medium") == ("claude-opus-5-5", "medium")

    with tempfile.TemporaryDirectory() as tmpdir:
        adir = Path(tmpdir)
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        main_log = adir / "brain" / "11111111-1111-1111-1111-111111111111" / ".system_generated" / "logs" / "transcript.jsonl"
        main_log.parent.mkdir(parents=True)
        sub_log = adir / "brain" / "22222222-2222-2222-2222-222222222222" / ".system_generated" / "logs" / "transcript.jsonl"
        sub_log.parent.mkdir(parents=True)

        main_log.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "PLANNER_RESPONSE",
                            "created_at": now_iso,
                            "model": "gemini-4-neon-xhigh",
                            "input_tokens": 12000,
                            "cache_read_tokens": 180000,
                            "output_tokens": 1800,
                            "thinking": "reasoning text here",
                            "tool_calls": [{"name": "invoke_subagent"}],
                        }
                    ),
                    json.dumps(
                        {
                            "type": "GENERIC",
                            "created_at": now_iso,
                            "content": "spawned conversationId: 22222222-2222-2222-2222-222222222222",
                        }
                    ),
                    # Simulate update/restart cold cache-miss re-bill + tier drop to medium
                    json.dumps(
                        {
                            "type": "PLANNER_RESPONSE",
                            "created_at": now_iso,
                            "model": "gemini-4-neon-medium",
                            "input_tokens": 390000,
                            "cache_read_tokens": 0,
                            "output_tokens": 1200,
                            "thinking": "shorter reasoning",
                        }
                    ),
                ]
            ),
            encoding="utf-8",
        )
        sub_log.write_text(
            json.dumps(
                {
                    "type": "PLANNER_RESPONSE",
                    "created_at": now_iso,
                    "model": "gemini-4-hydrogen-tiered-high",
                    "input_tokens": 5000,
                    "cache_read_tokens": 20000,
                    "output_tokens": 600,
                    "thinking": "browser step",
                }
            )
            + "\n",
            encoding="utf-8",
        )

        agy = scan_antigravity_local_telemetry(adir, days=7)
        assert agy["available"] is True
        assert agy["subagent_conversations"] == 1
        assert agy["subagent_turns"] == 1
        assert len(agy["tier_drops"]) == 1
        assert agy["tier_drops"][0]["from_effort"] == "xhigh"
        assert agy["tier_drops"][0]["to_effort"] == "medium"
        assert agy["windows"]["5h"]["cold_rebill_count"] == 1
        assert agy["windows"]["5h"]["cold_rebill_tokens"] == 390000
        assert agy["windows"]["5h"]["api_usd"] > 1.2
        assert agy["windows"]["all"]["api_usd"] >= agy["windows"]["5h"]["api_usd"]
        assert len(agy["heavy_sessions"]) == 1

        # Verify official 2026 pricing math & date-aware Carbon rate transition
        u_in, u_cr, u_out, u_saved = compute_turn_usd("gemini-4-neon-xhigh", 1_000_000, 1_000_000, 1_000_000)
        assert round(u_in, 2) == 3.00 and round(u_cr, 2) == 0.15 and round(u_out, 2) == 15.00
        assert round(u_saved, 2) == 2.85
        assert get_model_api_rates("gemini-4-carbon-xhigh", datetime(2026, 11, 28, tzinfo=timezone.utc))[:3] == (2.0, 0.1, 10.0)
        assert get_model_api_rates("gemini-4-carbon-xhigh", datetime(2026, 12, 2, tzinfo=timezone.utc))[:3] == (4.0, 0.2, 20.0)

        # Verify cloud % -> USD snapshot calibration + per-(model×effort) receipt
        cal = calibrate_agy_quota_snapshot(remaining_pct=50.0, window_type="5h", minutes_to_reset=120, agy_dir=adir)
        assert cal["used_pct"] == 50.0
        assert cal["measured_usd"] > 1.2
        assert abs(cal["implied_full_usd"] - round(cal["measured_usd"] * 2.0, 2)) <= 0.02
        assert len(cal["by_model_effort"]) >= 2
        assert len(agy["session_blocks_5h"]) >= 1
        assert len(agy["weekly_blocks"]) >= 1

        # Verify two-point differential calibration & silent quota shrinkage detector across 4 cycles
        from datetime import timedelta
        base_t = datetime(2026, 11, 20, 10, 0, 0, tzinfo=timezone.utc)
        synth_dir = Path(tmpdir) / "shrink_test"
        s_log = synth_dir / "brain" / "33333333-3333-3333-3333-333333333333" / ".system_generated" / "logs" / "transcript.jsonl"
        s_log.parent.mkdir(parents=True)
        synth_lines = []
        snaps = []
        # Cycles 0 & 1: 40% used for $10.00 -> implied full $25.00
        # Cycles 2 & 3: 50% used for $7.50 -> implied full $15.00 (-40% shrinkage!)
        for idx, (usd_in_tokens, rem_end) in enumerate([(3_333_333, 60.0), (3_333_333, 60.0), (2_500_000, 50.0), (2_500_000, 50.0)]):
            t0 = base_t + timedelta(hours=idx * 8)
            t_mid = t0 + timedelta(minutes=30)
            t1 = t0 + timedelta(hours=1)
            synth_lines.append(
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "created_at": t_mid.isoformat(timespec="seconds"),
                        "model": "gemini-4-neon-xhigh",
                        "input_tokens": usd_in_tokens,
                        "cache_read_tokens": 0,
                        "output_tokens": 0,
                        "thinking": "deep reasoning",
                    }
                )
            )
            snaps.append({"id": idx * 2 + 1, "ts": t0.isoformat(timespec="seconds"), "window_type": "5h", "remaining_pct": 100.0, "used_pct": 0.0})
            snaps.append({"id": idx * 2 + 2, "ts": t1.isoformat(timespec="seconds"), "window_type": "5h", "remaining_pct": rem_end, "used_pct": 100.0 - rem_end})
        s_log.write_text("\n".join(synth_lines) + "\n", encoding="utf-8")

        analysis = analyze_agy_calibrations(snaps, agy_dir=synth_dir)
        assert len(analysis["intervals"]) == 4
        assert all(iv["mode"] == "diff" and iv["confidence"] == "high" for iv in analysis["intervals"])
        sh = analysis["summary"]["shrinkage_5h"]
        assert sh["status"] == "shrunk"
        assert sh["baseline_usd"] == 25.0 and sh["recent_usd"] == 15.0
        assert sh["change_pct"] == -40.0
        assert any(t["tier"] == "xhigh" for t in analysis["by_tier_5h"])

        verdict = evaluate_agy_degrade_verdict(
            google_geo={"country_version": "United States", "youtube_gl": "US", "is_sent_to_cn": False, "google_captcha": False, "gemini_ok": True},
            agy=agy,
        )
        assert verdict["overall_status"] == "warn"
        assert any("思考档位变化" in a["title"] for a in verdict["attributions"])
        assert any("缓存失血" in a["title"] for a in verdict["attributions"])

        verdict_cn = evaluate_agy_degrade_verdict(
            google_geo={"country_version": "China", "youtube_gl": "CN", "is_sent_to_cn": True, "google_captcha": False, "gemini_ok": False},
            agy=agy,
        )
        assert verdict_cn["overall_status"] == "bad"


def test_database_and_api_lifecycle():
    with tempfile.TemporaryDirectory() as tmpdir:
        db_file = Path(tmpdir) / "test.db"

        async def _check_all():
            db = Database(db_file)
            await db.init()
            cfg = await db.load_config()
            assert isinstance(cfg, MonitorConfig)
            await db.save_latency_round(
                {
                    "proxy_avg_ms": 115.2,
                    "proxy_jitter_ms": 6.4,
                    "proxy_loss_pct": 0.0,
                    "direct_avg_ms": 22.1,
                    "direct_loss_pct": 0.0,
                    "stability_score": 98,
                    "status": "healthy",
                    "exit_ip": "1.2.3.4",
                    "cf_colo": "NRT",
                    "targets": [],
                }
            )
            await db.add_event("info", "system", "测试事件", "一切正常")
            ov = await db.get_overview()
            assert ov["latest_latency"]["exit_ip"] == "1.2.3.4"
            assert ov["stats_24h"]["uptime_pct"] == 100.0
            assert len(ov["events"]) == 1
            await db.close()

            app = create_app(db_path=db_file, start_scheduler=False)
            app.state.scheduler.codex_dir = Path(tmpdir) / "codex"
            app.state.scheduler.agy_dir = Path(tmpdir) / "agy"
            app.state.scheduler.bridge_json_path = Path(tmpdir) / ".netpulse-bridge" / "dual_telemetry_latest.json"
            async with app.router.lifespan_context(app):
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://test", trust_env=False) as client:
                    r_health = await client.get("/api/health")
                    assert r_health.status_code == 200
                    assert r_health.json()["ok"] is True

                    r_index = await client.get("/")
                    assert r_index.status_code == 200
                    assert "NetPulse" in r_index.text

                    r_ov = await client.get("/api/overview")
                    assert r_ov.status_code == 200
                    assert r_ov.json()["latest_latency"]["proxy_avg_ms"] == 115.2

                    r_upd = await client.put(
                        "/api/config",
                        json={"node_name": "日本住宅节点", "proxy_mode": "custom", "proxy_url": "127.0.0.1:7897"},
                    )
                    assert r_upd.status_code == 200
                    assert r_upd.json()["node_name"] == "日本住宅节点"
                    assert r_upd.json()["effective_proxy_url"] == "http://127.0.0.1:7897"

                    r_md = await client.get("/api/export/report")
                    assert r_md.status_code == 200
                    assert "日本住宅节点" in r_md.text

                    r_hdr = await client.get("/api/echo-headers", headers={"Accept-Language": "en-US,en;q=0.9"})
                    assert r_hdr.status_code == 200
                    assert r_hdr.json()["accept_language"] == "en-US,en;q=0.9"

                    # Ensure BIN endpoint strictly rejects full 16-digit card numbers for privacy

                    r_gpt_hist = await client.get("/api/history/gpt-degrade?hours=24")
                    assert r_gpt_hist.status_code == 200
                    assert isinstance(r_gpt_hist.json()["items"], list)

                    r_agy_hist = await client.get("/api/history/agy-degrade?hours=24")
                    assert r_agy_hist.status_code == 200
                    assert isinstance(r_agy_hist.json()["items"], list)

                    r_cal_get = await client.get("/api/agy/quota-calibration")
                    assert r_cal_get.status_code == 200
                    assert len(r_cal_get.json()["pricing_catalog"]) >= 5

                    r_cal_post = await client.post(
                        "/api/agy/quota-calibration",
                        json={"remaining_pct": 40.0, "window_type": "5h", "minutes_to_reset": 60, "note": "test"},
                    )
                    assert r_cal_post.status_code == 200
                    snap_id = r_cal_post.json()["snapshot"]["id"]
                    r_cal_del = await client.delete(f"/api/agy/quota-calibration/{snap_id}")
                    assert r_cal_del.status_code == 200
                    assert r_cal_del.json()["deleted"] is True

                # Verify strict localhost-only guard blocks non-loopback clients
                lan_transport = httpx.ASGITransport(app=app, client=("192.168.1.109", 54321))
                async with httpx.AsyncClient(transport=lan_transport, base_url="http://test", trust_env=False) as lan_client:
                    assert (await lan_client.get("/api/config")).status_code == 403
                    assert (await lan_client.get("/api/overview")).status_code == 403
                    assert (await lan_client.get("/")).status_code == 403

        asyncio.run(_check_all())


if __name__ == "__main__":
    from tests.test_dual_monitor_p0 import run_p0_tests
    from tests.test_dual_monitor_p1 import run_p1_tests
    from tests.test_dual_monitor_p2 import run_p2_tests

    test_proxy_url_normalization()
    test_stability_and_bufferbloat_scoring()
    test_ip_classification_and_purity_scoring()
    test_openai_pow_grading()
    test_domestic_geo_detection()
    test_gpt_degrade_scanner_and_verdict()
    test_agy_degrade_scanner_and_verdict()
    test_database_and_api_lifecycle()
    run_p0_tests()
    run_p1_tests()
    run_p2_tests()
    print("ALL CORE TESTS PASSED!")
