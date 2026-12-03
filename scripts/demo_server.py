"""Launch NetPulse with 100% synthetic demo data in an isolated temp directory.

Safe for screenshots, GIFs, and UI previews:
- Uses an ephemeral SQLite DB inside tempfile.TemporaryDirectory()
- Points Codex / Antigravity telemetry directories to empty temp folders
- Never reads real ~/.codex, ~/.gemini/antigravity, or ./data/netpulse.db
- Defaults to port 8766 so it never collides with a running local instance on 8765
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import tempfile
import threading
import time
import webbrowser
from datetime import datetime, timedelta, timezone
from pathlib import Path

import uvicorn

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from netpulse.app import create_app
from netpulse.cognition.canary import SUITE_VERSION
from netpulse.config import MonitorConfig
from netpulse.db import Database


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


async def seed_demo_database(db: Database) -> None:
    now = datetime.now(timezone.utc)
    await db.save_config(
        MonitorConfig(
            node_name="US-West Residential Demo",
            proxy_mode="direct",
            auto_monitor_enabled=False,
            background_network_probes_enabled=False,
        )
    )

    # 1. Synthetic latency history (100% healthy, RFC 5737 TEST-NET-2 IP)
    for i in range(18, 0, -1):
        ts = _iso(now - timedelta(minutes=i * 5))
        p_ms = 112.0 + (i % 5) * 4.2
        d_ms = 23.0 + (i % 3) * 1.6
        await db.save_latency_round(
            {
                "ts": ts,
                "proxy_avg_ms": round(p_ms, 1),
                "proxy_jitter_ms": round(2.8 + (i % 4) * 0.6, 1),
                "proxy_loss_pct": 0.0,
                "direct_avg_ms": round(d_ms, 1),
                "direct_loss_pct": 0.0,
                "stability_score": 98,
                "status": "healthy",
                "exit_ip": "198.51.100.42",
                "cf_colo": "SJC",
                "targets": [
                    {
                        "id": "cloudflare",
                        "name": "Cloudflare Edge",
                        "channel": "proxy",
                        "avg_ms": round(p_ms - 14, 1),
                        "first_ms": round(p_ms - 10, 1),
                        "jitter_ms": 2.1,
                        "loss_pct": 0.0,
                        "failed": 0,
                        "ok": True,
                    },
                    {
                        "id": "openai",
                        "name": "OpenAI / ChatGPT",
                        "channel": "proxy",
                        "avg_ms": round(p_ms + 8, 1),
                        "first_ms": round(p_ms + 11, 1),
                        "jitter_ms": 3.4,
                        "loss_pct": 0.0,
                        "failed": 0,
                        "ok": True,
                    },
                    {
                        "id": "direct_cn",
                        "name": "Direct Baseline",
                        "channel": "direct",
                        "avg_ms": round(d_ms, 1),
                        "first_ms": round(d_ms + 2, 1),
                        "jitter_ms": 1.2,
                        "loss_pct": 0.0,
                        "failed": 0,
                        "ok": True,
                    },
                ],
            }
        )

    # 2. Synthetic clean residential IP report (RFC 5737 TEST-NET-2 & TEST-NET-3)
    await db.save_ip_report(
        {
            "ts": _iso(now - timedelta(minutes=8)),
            "trigger": "demo",
            "proxy_ipv4": "198.51.100.42",
            "proxy_ipv6": "",
            "direct_ipv4": "203.0.113.15",
            "country_code": "US",
            "country": "United States",
            "city": "San Jose",
            "asn": "AS64512",
            "org": "Example Fiber Networks",
            "isp": "Example Residential Fiber",
            "ip_type": "isp",
            "is_native": 1,
            "purity_score": 96,
            "risk_level": "low",
            "dnsbl_listed": 0,
            "dnsbl_checked": 8,
            "breakdown": [
                {"label": "Residential ISP", "delta": 0, "level": "good", "detail": "Clean residential ASN (demo)"},
                {"label": "DNSBL 0/8 Listed", "delta": 0, "level": "good", "detail": "No blacklist hits"},
            ],
        }
    )

    # 3. Synthetic dual-monitor usage ledger + quota observations (BOTH 5h & weekly for BOTH providers)
    usage_events = [
        {
            "event_key": f"demo-codex-5h-{idx}",
            "provider": "codex",
            "ts": _iso(now - timedelta(minutes=idx * 22)),
            "session_id": "demo-codex-session-01",
            "role": "main_chat",
            "model": "gpt-5.3-codex",
            "base_model": "gpt-5.3-codex",
            "effort": "high",
            "uncached_input": 16200,
            "cached_input": 138000,
            "output_tokens": 2450,
            "reasoning_tokens": 1750,
            "api_usd": 1.38,
            "codex_credits": 1.38,
            "cache_saved_usd": 0.62,
            "thinking_chars": 0,
            "has_thinking": True,
            "is_cold_rebill": False,
            "is_billable": True,
        }
        for idx in range(1, 5)
    ] + [
        {
            "event_key": f"demo-codex-week-{idx}",
            "provider": "codex",
            "ts": _iso(now - timedelta(days=idx, hours=2)),
            "session_id": f"demo-codex-session-d{idx}",
            "role": "main_chat",
            "model": "gpt-5.3-codex",
            "base_model": "gpt-5.3-codex",
            "effort": "high",
            "uncached_input": 28000,
            "cached_input": 220000,
            "output_tokens": 4100,
            "reasoning_tokens": 2900,
            "api_usd": 3.85,
            "codex_credits": 3.85,
            "cache_saved_usd": 1.40,
            "thinking_chars": 0,
            "has_thinking": True,
            "is_cold_rebill": False,
            "is_billable": True,
        }
        for idx in range(1, 4)
    ] + [
        {
            "event_key": f"demo-agy-5h-{idx}",
            "provider": "antigravity",
            "ts": _iso(now - timedelta(minutes=idx * 26)),
            "session_id": "demo-agy-session-01",
            "role": "main_chat",
            "model": "gemini-4-hydrogen-xhigh",
            "base_model": "gemini-4-hydrogen",
            "effort": "xhigh",
            "uncached_input": 420000,
            "cached_input": 2400000,
            "output_tokens": 52000,
            "reasoning_tokens": 34000,
            "api_usd": 2.15,
            "codex_credits": 0.0,
            "cache_saved_usd": 0.84,
            "thinking_chars": 3200,
            "has_thinking": True,
            "is_cold_rebill": False,
            "is_billable": True,
        }
        for idx in range(1, 5)
    ] + [
        {
            "event_key": f"demo-agy-week-{idx}",
            "provider": "antigravity",
            "ts": _iso(now - timedelta(days=idx, hours=3)),
            "session_id": f"demo-agy-session-d{idx}",
            "role": "main_chat",
            "model": "gemini-4-hydrogen-xhigh",
            "base_model": "gemini-4-hydrogen",
            "effort": "xhigh",
            "uncached_input": 950000,
            "cached_input": 5600000,
            "output_tokens": 118000,
            "reasoning_tokens": 76000,
            "api_usd": 5.40,
            "codex_credits": 0.0,
            "cache_saved_usd": 1.95,
            "thinking_chars": 4900,
            "has_thinking": True,
            "is_cold_rebill": False,
            "is_billable": True,
        }
        for idx in range(1, 4)
    ]

    observations = [
        # Codex 5h & weekly
        {
            "idempotency_key": "demo-codex-5h-1",
            "provider": "codex",
            "window_type": "5h",
            "limit_id": "primary",
            "window_minutes": 300,
            "observed_at": _iso(now - timedelta(hours=2)),
            "used_pct": 10.0,
            "remaining_pct": 90.0,
            "resets_at": _iso(now + timedelta(hours=2, minutes=52)),
            "source": "demo_seed",
            "plan_type": "pro",
        },
        {
            "idempotency_key": "demo-codex-5h-2",
            "provider": "codex",
            "window_type": "5h",
            "limit_id": "primary",
            "window_minutes": 300,
            "observed_at": _iso(now - timedelta(minutes=6)),
            "used_pct": 38.0,
            "remaining_pct": 62.0,
            "resets_at": _iso(now + timedelta(hours=2, minutes=52)),
            "source": "demo_seed",
            "plan_type": "pro",
        },
        {
            "idempotency_key": "demo-codex-week-1",
            "provider": "codex",
            "window_type": "weekly",
            "limit_id": "secondary",
            "window_minutes": 10080,
            "observed_at": _iso(now - timedelta(days=3)),
            "used_pct": 8.0,
            "remaining_pct": 92.0,
            "resets_at": _iso(now + timedelta(days=3, hours=18)),
            "source": "demo_seed",
            "plan_type": "pro",
        },
        {
            "idempotency_key": "demo-codex-week-2",
            "provider": "codex",
            "window_type": "weekly",
            "limit_id": "secondary",
            "window_minutes": 10080,
            "observed_at": _iso(now - timedelta(minutes=6)),
            "used_pct": 29.0,
            "remaining_pct": 71.0,
            "resets_at": _iso(now + timedelta(days=3, hours=18)),
            "source": "demo_seed",
            "plan_type": "pro",
        },
        # Antigravity 5h & weekly (Gemini pool)
        {
            "idempotency_key": "demo-agy-5h-1",
            "provider": "antigravity",
            "window_type": "5h",
            "limit_id": "gemini",
            "window_minutes": 300,
            "observed_at": _iso(now - timedelta(hours=2)),
            "used_pct": 6.0,
            "remaining_pct": 94.0,
            "resets_at": _iso(now + timedelta(hours=3, minutes=14)),
            "source": "demo_seed",
            "plan_type": "ultra",
        },
        {
            "idempotency_key": "demo-agy-5h-2",
            "provider": "antigravity",
            "window_type": "5h",
            "limit_id": "gemini",
            "window_minutes": 300,
            "observed_at": _iso(now - timedelta(minutes=5)),
            "used_pct": 26.0,
            "remaining_pct": 74.0,
            "resets_at": _iso(now + timedelta(hours=3, minutes=14)),
            "source": "demo_seed",
            "plan_type": "ultra",
        },
        {
            "idempotency_key": "demo-agy-week-1",
            "provider": "antigravity",
            "window_type": "weekly",
            "limit_id": "gemini",
            "window_minutes": 10080,
            "observed_at": _iso(now - timedelta(days=3)),
            "used_pct": 10.0,
            "remaining_pct": 90.0,
            "resets_at": _iso(now + timedelta(days=4, hours=11)),
            "source": "demo_seed",
            "plan_type": "ultra",
        },
        {
            "idempotency_key": "demo-agy-week-2",
            "provider": "antigravity",
            "window_type": "weekly",
            "limit_id": "gemini",
            "window_minutes": 10080,
            "observed_at": _iso(now - timedelta(minutes=5)),
            "used_pct": 32.0,
            "remaining_pct": 68.0,
            "resets_at": _iso(now + timedelta(days=4, hours=11)),
            "source": "demo_seed",
            "plan_type": "ultra",
        },
    ]
    await db.commit_telemetry_batch([], usage_events, observations)

    # 3b. Antigravity quota snapshots (powers 5h & weekly bars on Dual AI Cockpit)
    await db.save_agy_quota_snapshot(
        {
            "idempotency_key": "demo-agy-snap-5h-1",
            "ts": _iso(now - timedelta(hours=2)),
            "window_type": "5h",
            "remaining_pct": 94.0,
            "minutes_to_reset": 300,
            "window_start_ts": _iso(now - timedelta(hours=2)),
            "measured_turns": 2,
            "measured_tokens": 110000,
            "measured_usd": 1.85,
            "usd_per_pct": 0.31,
            "implied_full_usd": 31.0,
        }
    )
    await db.save_agy_quota_snapshot(
        {
            "idempotency_key": "demo-agy-snap-5h-2",
            "ts": _iso(now - timedelta(minutes=5)),
            "window_type": "5h",
            "remaining_pct": 74.0,
            "minutes_to_reset": 194,
            "window_start_ts": _iso(now - timedelta(hours=2)),
            "measured_turns": 6,
            "measured_tokens": 820000,
            "measured_usd": 8.60,
            "usd_per_pct": 0.33,
            "implied_full_usd": 33.0,
        }
    )
    await db.save_agy_quota_snapshot(
        {
            "idempotency_key": "demo-agy-snap-week-1",
            "ts": _iso(now - timedelta(days=3)),
            "window_type": "weekly",
            "remaining_pct": 90.0,
            "minutes_to_reset": 10080,
            "window_start_ts": _iso(now - timedelta(days=3)),
            "measured_turns": 8,
            "measured_tokens": 1200000,
            "measured_usd": 10.2,
            "usd_per_pct": 1.02,
            "implied_full_usd": 102.0,
        }
    )
    await db.save_agy_quota_snapshot(
        {
            "idempotency_key": "demo-agy-snap-week-2",
            "ts": _iso(now - timedelta(minutes=5)),
            "window_type": "weekly",
            "remaining_pct": 68.0,
            "minutes_to_reset": 6420,
            "window_start_ts": _iso(now - timedelta(days=3)),
            "measured_turns": 24,
            "measured_tokens": 3950000,
            "measured_usd": 32.6,
            "usd_per_pct": 1.02,
            "implied_full_usd": 102.0,
        }
    )

    # 4. Synthetic blind canary exam records (clearly synthetic scores & costs)
    await db.save_canary_run(
        {
            "run_id": "demo-canary-agy-01",
            "batch_id": "demo-batch-01",
            "ts": _iso(now - timedelta(minutes=18)),
            "provider": "antigravity",
            "run_kind": "canary",
            "run_seq": 1,
            "instance_id": "0123456789abcdef",
            "model": "gemini-4-hydrogen-xhigh",
            "base_model": "gemini-4-hydrogen",
            "effort": "xhigh",
            "suite_version": SUITE_VERSION,
            "status": "completed",
            "total_score": 98.0,
            "latency_ms": 134500,
            "api_usd": 0.21,
            "codex_credits": 0.0,
            "uncached_input": 1580,
            "cached_input": 0,
            "output_tokens": 2080,
            "reasoning_tokens": 1760,
            "error_code": "",
            "tasks": [
                {"id": "t1", "score": 20, "max_score": 20, "passed": True, "error_code": ""},
                {"id": "t2", "score": 20, "max_score": 20, "passed": True, "error_code": ""},
                {"id": "t3", "score": 20, "max_score": 20, "passed": True, "error_code": ""},
                {"id": "t4", "score": 18, "max_score": 20, "passed": True, "error_code": ""},
                {"id": "t5", "score": 20, "max_score": 20, "passed": True, "error_code": ""},
            ],
        },
        usage_event=None,
    )
    await db.save_canary_run(
        {
            "run_id": "demo-canary-codex-01",
            "batch_id": "demo-batch-01",
            "ts": _iso(now - timedelta(minutes=32)),
            "provider": "codex",
            "run_kind": "canary",
            "run_seq": 1,
            "instance_id": "fedcba9876543210",
            "model": "gpt-5.3-codex",
            "base_model": "gpt-5.3-codex",
            "effort": "high",
            "suite_version": SUITE_VERSION,
            "status": "completed",
            "total_score": 94.0,
            "latency_ms": 106800,
            "api_usd": 0.18,
            "codex_credits": 0.18,
            "uncached_input": 1490,
            "cached_input": 0,
            "output_tokens": 1890,
            "reasoning_tokens": 1380,
            "error_code": "",
            "tasks": [
                {"id": "t1", "score": 20, "max_score": 20, "passed": True, "error_code": ""},
                {"id": "t2", "score": 20, "max_score": 20, "passed": True, "error_code": ""},
                {"id": "t3", "score": 18, "max_score": 20, "passed": True, "error_code": ""},
                {"id": "t4", "score": 16, "max_score": 20, "passed": True, "error_code": ""},
                {"id": "t5", "score": 20, "max_score": 20, "passed": True, "error_code": ""},
            ],
        },
        usage_event=None,
    )

    # 5. Synthetic cached official reset radar cards (matches renderSingleResetSignal schema)
    checked_iso = _iso(now - timedelta(minutes=2))
    codex_post = {
        "is_original": True,
        "handle": "thsottiaux",
        "age_label": "3h ago",
        "probability_pct": 85,
        "link": "https://x.com/thsottiaux",
        "text": "[Demo] Rolling out a global weekly rate-limit reset for Pro/Plus seats tomorrow before EOD PST.",
        "text_zh": "【演示数据】将于明天美西时间日终前，面向所有 Pro/Plus 席位滚动执行全员周额度重置。",
        "timing_kind": "eod_window",
        "reset_time_label": "Demo · Est. within 24h (PST EOD)",
    }
    agy_post = {
        "is_original": True,
        "handle": "_mohansolo",
        "age_label": "5h ago",
        "probability_pct": 100,
        "link": "https://x.com/_mohansolo",
        "text": "[Demo] Quota reset is live for all Antigravity users alongside today's update.",
        "text_zh": "【演示数据】伴随今日版本更新，Antigravity 全员额度重置现已正式上线。",
        "timing_kind": "executed",
        "reset_time_label": "Demo · Official reset announced & rolling out",
    }
    await db.save_reset_signals_cache(
        {
            "schema_version": 2,
            "checked_at": checked_iso,
            "providers": {
                "codex": {
                    "provider": "codex",
                    "handles": ["thsottiaux"],
                    "tone": "good",
                    "badge": "🟢 极高概率重置 · 85%",
                    "probability_pct": 85,
                    "checked_at": checked_iso,
                    "timing_kind": "eod_window",
                    "reset_time_label": codex_post["reset_time_label"],
                    "headline": codex_post["text_zh"],
                    "reasons": ["Official Lead Handle", "Explicit Reset Window", "High Recency Weight"],
                    "top_post": codex_post,
                    "posts": [codex_post],
                },
                "antigravity": {
                    "provider": "antigravity",
                    "handles": ["_mohansolo"],
                    "tone": "good",
                    "badge": "🟢 已官宣重置 · 100%",
                    "probability_pct": 100,
                    "checked_at": checked_iso,
                    "timing_kind": "executed",
                    "reset_time_label": agy_post["reset_time_label"],
                    "headline": agy_post["text_zh"],
                    "reasons": ["Official Lead Handle", "Confirmed Live Reset"],
                    "top_post": agy_post,
                    "posts": [agy_post],
                },
            },
        }
    )


def _open_browser_later(url: str) -> None:
    time.sleep(1.0)
    try:
        webbrowser.open(url)
    except Exception:
        return


def main() -> int:
    parser = argparse.ArgumentParser(description="Run NetPulse with 100% synthetic demo data (zero private telemetry)")
    parser.add_argument("--port", type=int, default=8766, help="Local port (default: 8766)")
    parser.add_argument("--lang", choices=("en", "zh"), default="", help="Initial UI language (en or zh)")
    parser.add_argument("--no-browser", action="store_true", help="Do not auto-open browser")
    args = parser.parse_args()

    with tempfile.TemporaryDirectory(prefix="netpulse_demo_") as tmp:
        root = Path(tmp)
        db_path = root / "demo_netpulse.db"
        empty_codex = root / "empty_codex"
        empty_agy = root / "empty_agy"
        empty_codex.mkdir()
        empty_agy.mkdir()

        async def _seed() -> None:
            db = Database(db_path)
            await db.init()
            try:
                await seed_demo_database(db)
            finally:
                await db.close()

        asyncio.run(_seed())

        app = create_app(db_path=db_path, start_scheduler=False)
        app.state.scheduler.codex_dir = empty_codex
        app.state.scheduler.agy_dir = empty_agy
        app.state.scheduler.bridge_json_path = root / "demo_bridge.json"

        suffix = f"/?lang={args.lang}" if args.lang else ""
        url = f"http://127.0.0.1:{args.port}{suffix}"
        print("========================================================")
        print("  NetPulse DEMO MODE (100% Synthetic Data / Zero Leaks)")
        print(f"  Dashboard: {url}")
        print(f"  English:   http://127.0.0.1:{args.port}/?lang=en")
        print(f"  Chinese:   http://127.0.0.1:{args.port}/?lang=zh")
        print("  Press Ctrl+C to stop and wipe the temporary demo DB.")
        print("========================================================")

        if not args.no_browser:
            threading.Thread(target=_open_browser_later, args=(url,), daemon=True).start()

        uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
