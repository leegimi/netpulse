"""Offline unit and API tests for the public X reset-signal radar."""

from __future__ import annotations

import asyncio
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from netpulse.app import create_app
from netpulse.probes.x_reset_radar import (
    _fetch_handle_posts,
    analyze_pasted_post,
    evaluate_provider_posts,
    extract_reset_timing,
    parse_x_rss_feed,
    score_single_post,
)

NOW = datetime(2026, 12, 2, 12, 30, 0, tzinfo=timezone.utc)

SAMPLE_TIBO_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>@thsottiaux</title>
<item>
  <title>Took a while longer to propagate, but all done. Tomorrow, we reset again. By EOD.</title>
  <description>&lt;p&gt;Took a while longer to propagate, but all done. Tomorrow, we reset again. Will just say by EOD.&lt;/p&gt;</description>
  <link>https://x.com/thsottiaux/status/2127987172976529572</link>
  <pubDate>Wed, 02 Dec 2026 04:44:12 GMT</pubDate>
</item>
<item>
  <title>Announcing ty 1.0</title>
  <description>&lt;p&gt;Announcing ty 1.0: fast type checker.&lt;/p&gt;</description>
  <link>https://x.com/charliermarsh/status/2127815087645671513</link>
  <pubDate>Tue, 01 Dec 2026 17:20:24 GMT</pubDate>
</item>
</channel></rss>"""

SAMPLE_AGY_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>@_mohansolo</title>
<item>
  <title>Resetting Gemini quota on AGY for all users</title>
  <description>&lt;p&gt;Resetting Gemini quota on AGY for all users.&lt;/p&gt;</description>
  <link>https://x.com/_mohansolo/status/2127648858826223888</link>
  <pubDate>Tue, 01 Dec 2026 06:19:52 GMT</pubDate>
</item>
</channel></rss>"""


def test_rss_parsing_and_scoring_levels():
    tibo_posts = parse_x_rss_feed(SAMPLE_TIBO_RSS, "thsottiaux")
    assert len(tibo_posts) == 2
    assert tibo_posts[0]["is_original"] is True
    assert tibo_posts[1]["is_original"] is False

    tibo_eval = evaluate_provider_posts("codex", tibo_posts, now_utc=NOW)
    assert tibo_eval["probability_pct"] == 100
    assert tibo_eval["top_post"]["signal_kind"] == "confirmed_upcoming"
    assert tibo_eval["tone"] == "good"
    assert tibo_eval["timing_kind"] == "eod_window"
    assert "12月3日 15:59" in tibo_eval["reset_time_label"]

    agy_posts = parse_x_rss_feed(SAMPLE_AGY_RSS, "_mohansolo")
    agy_eval = evaluate_provider_posts("antigravity", agy_posts, now_utc=NOW)
    assert agy_eval["probability_pct"] == 100
    assert agy_eval["top_post"]["signal_kind"] == "confirmed_recent"
    assert agy_eval["timing_kind"] == "executed"
    assert "12月1日 14:19" in agy_eval["reset_time_label"]

    # Explicit clock time with PST timezone converts accurately to Beijing time (UTC+8).
    exact = extract_reset_timing(
        "Global reset tomorrow around 4pm PST. We're so back",
        datetime(2026, 12, 1, 6, 13, 50, tzinfo=timezone.utc),
        NOW,
        "confirmed_upcoming",
    )
    assert exact["timing_kind"] == "exact" and "12月2日 08:00" in exact["reset_time_label"]

    # Explicit denial overrides to 0%.
    denied = score_single_post(
        {
            "handle": "thsottiaux",
            "link": "https://x.com/thsottiaux/status/1",
            "published_at": "2026-12-02T11:00:00+00:00",
            "text": "Just to clarify: we are not resetting weekly limits this weekend.",
            "quoted_text": "",
            "is_original": True,
        },
        now_utc=NOW,
    )
    assert denied["probability_pct"] == 0 and denied["signal_kind"] == "denied"

    # Strong quota + compensation hint gives 60-85% without claiming 100%.
    hint = analyze_pasted_post(
        "antigravity",
        "We are looking into the billing bug affecting weekly quota and working on a fix with extra usage soon.",
        now_utc=NOW,
    )
    assert 60 <= hint["probability_pct"] <= 85

    # Routine casual post stays low.
    quiet = analyze_pasted_post("codex", "Should we rebrand Codex to Cursor", now_utc=NOW)
    assert quiet["probability_pct"] <= 15


def test_api_cache_manual_refresh_and_paste():
    async def check(root: Path):
        app = create_app(db_path=root / "test.db", start_scheduler=False)
        fresh_now = datetime.now(timezone.utc)
        mock_payload = {
            "schema_version": 2,
            "checked_at": fresh_now.isoformat(),
            "cache_ttl_sec": 600,
            "cached": False,
            "providers": {
                "antigravity": evaluate_provider_posts(
                    "antigravity", parse_x_rss_feed(SAMPLE_AGY_RSS, "_mohansolo"), now_utc=NOW,
                ),
                "codex": evaluate_provider_posts(
                    "codex", parse_x_rss_feed(SAMPLE_TIBO_RSS, "thsottiaux"), now_utc=NOW,
                ),
            },
        }
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test", trust_env=False) as client:
                # Initial GET must be pure local read (no outbound call).
                init = (await client.get("/api/dual-monitor/reset-signals")).raise_for_status().json()
                assert init["providers"]["codex"]["status"] == "untested"

                mock_fetch = AsyncMock(return_value=mock_payload)
                with patch("netpulse.scheduler.fetch_reset_signals", mock_fetch):
                    first = (await client.post("/api/dual-monitor/reset-signals/refresh", json={})).raise_for_status().json()
                    assert first["cached"] is False
                    assert first["providers"]["codex"]["probability_pct"] == 100
                    assert first["providers"]["antigravity"]["probability_pct"] == 100
                    assert mock_fetch.await_count == 1

                    # Second call within 10 min hits cache (no second fetch).
                    second = (await client.post("/api/dual-monitor/reset-signals/refresh", json={})).raise_for_status().json()
                    assert second["cached"] is True
                    assert mock_fetch.await_count == 1

                    # Force refresh bypasses cache.
                    forced = (await client.post("/api/dual-monitor/reset-signals/refresh", json={"force": True})).raise_for_status().json()
                    assert forced["cached"] is False
                    assert mock_fetch.await_count == 2

                # If a later forced refresh hits upstream 404, previous valid cached report is preserved.
                failed_payload = {
                    "schema_version": 1,
                    "checked_at": fresh_now.isoformat(),
                    "cache_ttl_sec": 600,
                    "cached": False,
                    "providers": {
                        "codex": evaluate_provider_posts("codex", [], now_utc=NOW, fetch_error="HTTP 404"),
                    },
                }
                with patch("netpulse.scheduler.fetch_reset_signals", AsyncMock(return_value=failed_payload)):
                    preserved = (
                        await client.post("/api/dual-monitor/reset-signals/refresh", json={"provider": "codex", "force": True})
                    ).raise_for_status().json()
                    assert preserved["providers"]["codex"]["status"] == "ok"
                    assert preserved["providers"]["codex"]["probability_pct"] == 100
                    assert "HTTP 404" in preserved["providers"]["codex"]["refresh_warning"]

                # Multi-mirror retry recovers when first mirror returns 404 and second returns 200.
                class _FakeResp:
                    def __init__(self, status_code: int, text: str = ""):
                        self.status_code = status_code
                        self.text = text

                class _FakeClient:
                    def __init__(self):
                        self.calls = 0

                    async def get(self, url, headers=None):
                        self.calls += 1
                        return _FakeResp(404, "") if self.calls == 1 else _FakeResp(200, SAMPLE_TIBO_RSS)

                fake_client = _FakeClient()
                posts, src, err = await _fetch_handle_posts(
                    fake_client, "thsottiaux",
                    ("https://fxtwitter.com/{handle}/feed.xml", "https://fixupx.com/{handle}/feed.xml"),
                    max_rounds=2, retry_delay_sec=0.0,
                )
                assert fake_client.calls == 2 and len(posts) == 2 and "fixupx.com" in src and err == ""

                # Offline paste analysis works with zero network.
                pasted = (
                    await client.post(
                        "/api/dual-monitor/reset-signals/analyze-text",
                        json={"provider": "codex", "text": "No reset planned today, thanks for asking."},
                    )
                ).raise_for_status().json()
                assert pasted["providers"]["codex"]["probability_pct"] == 0

    with tempfile.TemporaryDirectory() as folder:
        asyncio.run(check(Path(folder)))


def run_x_reset_radar_tests():
    with patch.object(httpx.AsyncHTTPTransport, "handle_async_request", side_effect=AssertionError("Outbound HTTP")):
        test_rss_parsing_and_scoring_levels()
        test_api_cache_manual_refresh_and_paste()
    print("ALL X RESET RADAR TESTS PASSED (2 tests)")


if __name__ == "__main__":
    run_x_reset_radar_tests()
