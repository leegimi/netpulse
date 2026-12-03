"""AI services, streaming media, and Google region/CAPTCHA unlock probes."""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any

from ..config import MonitorConfig
from ..db import utc_now_iso
from ..http_client import create_async_client

# Regions unsupported by OpenAI / Claude (non-exhaustive common blocked ones)
OPENAI_BLOCKED_LOCS = {"CN", "HK", "MO", "RU", "BY", "KP", "IR", "SY", "CU", "VE"}


async def _check_chatgpt(config: MonitorConfig) -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        async with create_async_client(config, channel="proxy", timeout=9.0, follow_redirects=True) as client:
            trace_r, api_r = await asyncio.gather(
                client.get("https://chatgpt.com/cdn-cgi/trace"),
                client.get("https://api.openai.com/v1/models"),
                return_exceptions=True,
            )
            ms = round((time.perf_counter() - t0) * 1000.0, 1)
            loc = ""
            warp = ""
            if not isinstance(trace_r, Exception) and trace_r.status_code == 200:
                for line in trace_r.text.splitlines():
                    if line.startswith("loc="):
                        loc = line.split("=", 1)[1].strip().upper()
                    elif line.startswith("warp="):
                        warp = line.split("=", 1)[1].strip()

            if isinstance(api_r, Exception):
                return {
                    "id": "chatgpt",
                    "name": "ChatGPT / OpenAI",
                    "category": "AI 服务",
                    "status": "error",
                    "region": loc,
                    "detail": f"API 探测超时或失败: {type(api_r).__name__}",
                    "latency_ms": ms,
                }

            body_lower = api_r.text.lower()
            if "unsupported_country_region_territory" in body_lower or (loc in OPENAI_BLOCKED_LOCS):
                return {
                    "id": "chatgpt",
                    "name": "ChatGPT / OpenAI",
                    "category": "AI 服务",
                    "status": "blocked",
                    "region": loc,
                    "detail": f"不支持的地区 ({loc or '受限地区'})",
                    "latency_ms": ms,
                }
            if api_r.status_code == 401 or api_r.status_code == 200:
                return {
                    "id": "chatgpt",
                    "name": "ChatGPT / OpenAI",
                    "category": "AI 服务",
                    "status": "unlocked",
                    "region": loc,
                    "detail": f"Web & API 均可用（地区 {loc or '未知'}）",
                    "latency_ms": ms,
                }
            if api_r.status_code == 403:
                return {
                    "id": "chatgpt",
                    "name": "ChatGPT / OpenAI",
                    "category": "AI 服务",
                    "status": "challenge",
                    "region": loc,
                    "detail": "触发 Cloudflare 拦截或风控 (HTTP 403)",
                    "latency_ms": ms,
                }
            return {
                "id": "chatgpt",
                "name": "ChatGPT / OpenAI",
                "category": "AI 服务",
                "status": "partial",
                "region": loc,
                "detail": f"HTTP {api_r.status_code}（地区 {loc or '未知'}）",
                "latency_ms": ms,
            }
    except Exception as exc:
        return {
            "id": "chatgpt",
            "name": "ChatGPT / OpenAI",
            "category": "AI 服务",
            "status": "error",
            "region": "",
            "detail": f"检测异常: {type(exc).__name__}",
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }


async def _check_claude(config: MonitorConfig) -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        async with create_async_client(config, channel="proxy", timeout=9.0, follow_redirects=False) as client:
            r = await client.get("https://claude.ai/login")
            ms = round((time.perf_counter() - t0) * 1000.0, 1)
            loc_hdr = r.headers.get("location", "")
            cf_mitigated = r.headers.get("cf-mitigated", "")
            body_lower = r.text[:4000].lower()

            if "app-unavailable-in-region" in loc_hdr.lower() or "unavailable in your region" in body_lower:
                return {
                    "id": "claude",
                    "name": "Claude (Anthropic)",
                    "category": "AI 服务",
                    "status": "blocked",
                    "region": "",
                    "detail": "当前地区不支持 Claude",
                    "latency_ms": ms,
                }
            if r.status_code in (200, 301, 302, 307, 308):
                return {
                    "id": "claude",
                    "name": "Claude (Anthropic)",
                    "category": "AI 服务",
                    "status": "unlocked",
                    "region": "",
                    "detail": "正常可访问，无地区封锁",
                    "latency_ms": ms,
                }
            if r.status_code == 403 or cf_mitigated:
                # Also check api.anthropic.com to differentiate CF browser check from hard IP ban
                api_r = await client.get("https://api.anthropic.com/v1/messages")
                if api_r.status_code in (400, 401, 405):
                    return {
                        "id": "claude",
                        "name": "Claude (Anthropic)",
                        "category": "AI 服务",
                        "status": "partial",
                        "region": "",
                        "detail": "API 可达，Web 端需过 Cloudflare 浏览器盾",
                        "latency_ms": ms,
                    }
                return {
                    "id": "claude",
                    "name": "Claude (Anthropic)",
                    "category": "AI 服务",
                    "status": "challenge",
                    "region": "",
                    "detail": f"被 Cloudflare 风控拦截 (HTTP {r.status_code})",
                    "latency_ms": ms,
                }
            return {
                "id": "claude",
                "name": "Claude (Anthropic)",
                "category": "AI 服务",
                "status": "partial",
                "region": "",
                "detail": f"HTTP {r.status_code}",
                "latency_ms": ms,
            }
    except Exception as exc:
        return {
            "id": "claude",
            "name": "Claude (Anthropic)",
            "category": "AI 服务",
            "status": "error",
            "region": "",
            "detail": f"检测异常: {type(exc).__name__}",
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }


async def _check_gemini(config: MonitorConfig) -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        async with create_async_client(
            config,
            channel="proxy",
            timeout=9.0,
            follow_redirects=True,
            headers={"Accept-Language": "en-US,en;q=0.9"},
        ) as client:
            r = await client.get("https://gemini.google.com/app")
            ms = round((time.perf_counter() - t0) * 1000.0, 1)
            text = r.text[:25000]
            final_url = str(r.url)
            region_match = re.search(r'"([A-Z]{2})"\s*,\s*"en', text) or re.search(
                r'countryCode["\']?\s*[:=]\s*["\']([A-Z]{2})["\']', text
            )
            region = region_match.group(1) if region_match else ""

            if "faq#regions" in final_url or "isn't currently supported in your country" in text.lower():
                return {
                    "id": "gemini",
                    "name": "Google Gemini",
                    "category": "AI 服务",
                    "status": "blocked",
                    "region": region,
                    "detail": "所在地区暂不支持 Gemini",
                    "latency_ms": ms,
                }
            if r.status_code == 200 and ("45631641,null,true" in text or "gemini.google.com" in final_url):
                return {
                    "id": "gemini",
                    "name": "Google Gemini",
                    "category": "AI 服务",
                    "status": "unlocked",
                    "region": region,
                    "detail": f"正常解锁可用{f' ({region})' if region else ''}",
                    "latency_ms": ms,
                }
            return {
                "id": "gemini",
                "name": "Google Gemini",
                "category": "AI 服务",
                "status": "partial",
                "region": region,
                "detail": f"HTTP {r.status_code}",
                "latency_ms": ms,
            }
    except Exception as exc:
        return {
            "id": "gemini",
            "name": "Google Gemini",
            "category": "AI 服务",
            "status": "error",
            "region": "",
            "detail": f"检测异常: {type(exc).__name__}",
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }


async def _check_google_purity(config: MonitorConfig) -> dict[str, Any]:
    """Check Google CAPTCHA risk (sorry page) & whether Google classifies the IP as CN ('送中')."""
    t0 = time.perf_counter()
    try:
        async with create_async_client(
            config,
            channel="proxy",
            timeout=9.0,
            follow_redirects=True,
            headers={"Accept-Language": "en-US,en;q=0.9"},
        ) as client:
            r = await client.get("https://www.google.com/search?q=speedtest&hl=en")
            ms = round((time.perf_counter() - t0) * 1000.0, 1)
            final_url = str(r.url)
            body = r.text[:25000]

            if "/sorry/" in final_url or "unusual traffic from your computer network" in body.lower():
                return {
                    "id": "google_captcha",
                    "name": "Google 搜索 / 送中检测",
                    "category": "风控与归属",
                    "status": "challenge",
                    "region": "",
                    "detail": "触发 Google 人机验证 (CAPTCHA / Unusual Traffic)",
                    "latency_ms": ms,
                }

            # Detect Google region via YouTube red / google domain / play store hint
            gl_match = re.search(r'"gl"\s*:\s*"([A-Z]{2})"', body)
            region = gl_match.group(1) if gl_match else ""
            if not region:
                try:
                    maps_r = await client.get("https://www.google.com/maps")
                    m = re.search(r'\["([A-Z]{2})","[^"]+",null,null,null,null,null,null,null,null,null,null', maps_r.text[:60000])
                    if m:
                        region = m.group(1)
                except Exception:
                    pass

            if region == "CN":
                return {
                    "id": "google_captcha",
                    "name": "Google 搜索 / 送中检测",
                    "category": "风控与归属",
                    "status": "challenge",
                    "region": "CN",
                    "detail": "无验证码，但 Google 识别归属地为 CN（疑似已被送中）",
                    "latency_ms": ms,
                }

            return {
                "id": "google_captcha",
                "name": "Google 搜索 / 送中检测",
                "category": "风控与归属",
                "status": "unlocked",
                "region": region or "正常",
                "detail": f"直通无验证码，未送中{f'（Google 归属 {region}）' if region else ''}",
                "latency_ms": ms,
            }
    except Exception as exc:
        return {
            "id": "google_captcha",
            "name": "Google 搜索 / 送中检测",
            "category": "风控与归属",
            "status": "error",
            "region": "",
            "detail": f"检测异常: {type(exc).__name__}",
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }


async def _check_netflix(config: MonitorConfig) -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        async with create_async_client(
            config,
            channel="proxy",
            timeout=10.0,
            follow_redirects=False,
            headers={"Accept-Language": "en-US,en;q=0.9"},
        ) as client:
            # 81280792 = Lego Ninjago (non-original), 80018499 = Test Patterns (original)
            r_non_orig, r_orig = await asyncio.gather(
                client.get("https://www.netflix.com/title/81280792"),
                client.get("https://www.netflix.com/title/80018499"),
                return_exceptions=True,
            )
            ms = round((time.perf_counter() - t0) * 1000.0, 1)

            def _extract_region(resp: Any) -> str:
                if isinstance(resp, Exception):
                    return ""
                orig_url = resp.headers.get("x-originating-url", "") or resp.headers.get("location", "")
                m = re.search(r"netflix\.com/([a-z]{2})(?:-en)?/", orig_url.lower())
                if m:
                    return m.group(1).upper()
                return "US" if resp.status_code == 200 else ""

            non_orig_ok = not isinstance(r_non_orig, Exception) and r_non_orig.status_code == 200
            orig_ok = not isinstance(r_orig, Exception) and r_orig.status_code == 200
            non_orig_403 = not isinstance(r_non_orig, Exception) and r_non_orig.status_code == 403

            if non_orig_ok:
                region = _extract_region(r_non_orig)
                return {
                    "id": "netflix",
                    "name": "Netflix",
                    "category": "流媒体",
                    "status": "unlocked",
                    "region": region,
                    "detail": f"完整解锁非自制剧（区域 {region or 'US'}）",
                    "latency_ms": ms,
                }
            if orig_ok:
                region = _extract_region(r_orig)
                return {
                    "id": "netflix",
                    "name": "Netflix",
                    "category": "流媒体",
                    "status": "partial",
                    "region": region,
                    "detail": "仅解锁 Netflix 自制剧（识别为机房/代理 IP）",
                    "latency_ms": ms,
                }
            if non_orig_403:
                return {
                    "id": "netflix",
                    "name": "Netflix",
                    "category": "流媒体",
                    "status": "blocked",
                    "region": "",
                    "detail": "被 Netflix 拒绝访问 (HTTP 403)",
                    "latency_ms": ms,
                }
            code = getattr(r_non_orig, "status_code", "ERR")
            return {
                "id": "netflix",
                "name": "Netflix",
                "category": "流媒体",
                "status": "blocked",
                "region": "",
                "detail": f"未解锁（响应状态 {code}）",
                "latency_ms": ms,
            }
    except Exception as exc:
        return {
            "id": "netflix",
            "name": "Netflix",
            "category": "流媒体",
            "status": "error",
            "region": "",
            "detail": f"检测异常: {type(exc).__name__}",
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }


async def _check_youtube(config: MonitorConfig) -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        async with create_async_client(
            config,
            channel="proxy",
            timeout=9.0,
            follow_redirects=True,
            headers={"Accept-Language": "en-US,en;q=0.9"},
        ) as client:
            r = await client.get("https://www.youtube.com/premium")
            ms = round((time.perf_counter() - t0) * 1000.0, 1)
            text = r.text[:120000]
            gl_m = re.search(r'"INNERTUBE_CONTEXT_GL"\s*:\s*"([A-Z]{2})"', text) or re.search(
                r'"countryCode"\s*:\s*"([A-Z]{2})"', text
            )
            region = gl_m.group(1) if gl_m else ""

            if "youtube premium is not available in your country" in text.lower():
                return {
                    "id": "youtube",
                    "name": "YouTube Premium",
                    "category": "流媒体",
                    "status": "blocked",
                    "region": region,
                    "detail": f"该地区不支持 Premium ({region or '受限'})",
                    "latency_ms": ms,
                }
            if region == "CN":
                return {
                    "id": "youtube",
                    "name": "YouTube Premium",
                    "category": "流媒体",
                    "status": "challenge",
                    "region": "CN",
                    "detail": "YouTube 识别地区为 CN（IP 疑似送中）",
                    "latency_ms": ms,
                }
            if r.status_code == 200:
                return {
                    "id": "youtube",
                    "name": "YouTube Premium",
                    "category": "流媒体",
                    "status": "unlocked",
                    "region": region or "可用",
                    "detail": f"完整支持 YouTube Premium（地区 {region or '未知'}）",
                    "latency_ms": ms,
                }
            return {
                "id": "youtube",
                "name": "YouTube Premium",
                "category": "流媒体",
                "status": "partial",
                "region": region,
                "detail": f"HTTP {r.status_code}",
                "latency_ms": ms,
            }
    except Exception as exc:
        return {
            "id": "youtube",
            "name": "YouTube Premium",
            "category": "流媒体",
            "status": "error",
            "region": "",
            "detail": f"检测异常: {type(exc).__name__}",
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }


async def _check_disney(config: MonitorConfig) -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        async with create_async_client(config, channel="proxy", timeout=9.0, follow_redirects=True) as client:
            r = await client.get("https://www.disneyplus.com/")
            ms = round((time.perf_counter() - t0) * 1000.0, 1)
            final_url = str(r.url)
            if "unavailable" in final_url.lower() or r.status_code == 403:
                return {
                    "id": "disney",
                    "name": "Disney+",
                    "category": "流媒体",
                    "status": "blocked",
                    "region": "",
                    "detail": "不可用或被区域封锁",
                    "latency_ms": ms,
                }
            reg_m = re.search(r"disneyplus\.com/([a-z]{2}-[a-z]{2})", final_url.lower())
            region = reg_m.group(1).split("-")[-1].upper() if reg_m else ""
            if r.status_code == 200:
                return {
                    "id": "disney",
                    "name": "Disney+",
                    "category": "流媒体",
                    "status": "unlocked",
                    "region": region,
                    "detail": f"可访问解锁{f'（区域 {region}）' if region else ''}",
                    "latency_ms": ms,
                }
            return {
                "id": "disney",
                "name": "Disney+",
                "category": "流媒体",
                "status": "partial",
                "region": region,
                "detail": f"HTTP {r.status_code}",
                "latency_ms": ms,
            }
    except Exception as exc:
        return {
            "id": "disney",
            "name": "Disney+",
            "category": "流媒体",
            "status": "error",
            "region": "",
            "detail": f"检测异常: {type(exc).__name__}",
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }


async def _check_tiktok(config: MonitorConfig) -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        async with create_async_client(config, channel="proxy", timeout=9.0, follow_redirects=True) as client:
            r = await client.get("https://www.tiktok.com/tiktok-redirect-check")
            ms = round((time.perf_counter() - t0) * 1000.0, 1)
            text = r.text[:40000]
            reg_m = re.search(r'"region"\s*:\s*"([A-Z]{2})"', text)
            region = reg_m.group(1) if reg_m else ""
            if region:
                return {
                    "id": "tiktok",
                    "name": "TikTok",
                    "category": "流媒体",
                    "status": "unlocked",
                    "region": region,
                    "detail": f"正常解锁（识别地区 {region}）",
                    "latency_ms": ms,
                }
            if r.status_code in (200, 404):
                return {
                    "id": "tiktok",
                    "name": "TikTok",
                    "category": "流媒体",
                    "status": "partial",
                    "region": "",
                    "detail": "站点可达（未返回明确区域字段）",
                    "latency_ms": ms,
                }
            return {
                "id": "tiktok",
                "name": "TikTok",
                "category": "流媒体",
                "status": "blocked",
                "region": "",
                "detail": f"访问受限 (HTTP {r.status_code})",
                "latency_ms": ms,
            }
    except Exception as exc:
        return {
            "id": "tiktok",
            "name": "TikTok",
            "category": "流媒体",
            "status": "error",
            "region": "",
            "detail": f"检测异常: {type(exc).__name__}",
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }


async def run_unlock_probe(config: MonitorConfig, exit_ip: str | None = None) -> dict[str, Any]:
    """Run AI, streaming, and Google risk probes with bounded concurrency (avoids proxy congestion)."""
    ts = utc_now_iso()
    sem = asyncio.Semaphore(3)

    async def _bounded(fn):
        async with sem:
            return await fn(config)

    checks = await asyncio.gather(
        _bounded(_check_chatgpt),
        _bounded(_check_claude),
        _bounded(_check_gemini),
        _bounded(_check_google_purity),
        _bounded(_check_netflix),
        _bounded(_check_youtube),
        _bounded(_check_disney),
        _bounded(_check_tiktok),
        return_exceptions=False,
    )
    passed = sum(1 for c in checks if c["status"] == "unlocked")
    return {
        "ts": ts,
        "exit_ip": exit_ip,
        "passed_count": passed,
        "total_count": len(checks),
        "items": checks,
    }
