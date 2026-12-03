"""AI platform readiness, ChatGPT Sentinel anti-degrade (PoW), Claude & Google/Antigravity safety probe."""

from __future__ import annotations

import asyncio
import re
import uuid
from typing import Any

from ..config import MonitorConfig
from ..db import utc_now_iso
from ..http_client import create_async_client
from .ip_quality import (
    _fetch_abuseipdb,
    _fetch_ip_api_com,
    _fetch_ipinfo,
    _fetch_ipqs,
    _fetch_scamalytics,
    _get_proxy_ipv6,
    quick_exit_ip_check,
)

# Common US Cloudflare POP IATA codes (non-exhaustive major ones for helpful edge locality labeling)
US_CF_COLOS = {
    "ATL", "AUS", "BOS", "BUF", "CLT", "CMH", "DEN", "DFW", "DTW", "EWR",
    "HNL", "IAD", "IAH", "IND", "JAX", "LAS", "LAX", "MCI", "MEM", "MIA",
    "MSP", "OKC", "OMA", "ORD", "ORF", "PDX", "PHL", "PHX", "PIT", "RDU",
    "RIC", "SAN", "SAT", "SEA", "SJC", "SLC", "SMF", "STL", "TPA",
}


def grade_openai_pow_difficulty(diff_hex: str | None) -> dict[str, Any]:
    """
    Interpret OpenAI Sentinel proofofwork.difficulty (6-hex threshold out of 0xffffff).
    Larger hex value => easier PoW => higher IP trust (NOT downgraded).
    Smaller hex value (e.g. 000032 / 000018) => hard PoW => classic ChatGPT degrade/high-risk signal.
    """
    if not diff_hex:
        return {
            "difficulty_hex": None,
            "numeric_value": None,
            "expected_hashes": None,
            "tier": "unknown",
            "label": "未返回 PoW 难度",
            "degrade_risk": "unknown",
        }
    clean = diff_hex.strip().lower().removeprefix("0x")
    try:
        val = int(clean, 16)
    except ValueError:
        return {
            "difficulty_hex": diff_hex,
            "numeric_value": None,
            "expected_hashes": None,
            "tier": "unknown",
            "label": f"未知格式 ({diff_hex})",
            "degrade_risk": "unknown",
        }

    # Normalize against standard 24-bit (6 hex digits) space 16,777,216
    space = 16 ** max(6, len(clean))
    expected_hashes = round(space / max(1, val), 1)

    if val >= 0x050000:
        return {
            "difficulty_hex": clean,
            "numeric_value": val,
            "expected_hashes": expected_hashes,
            "tier": "excellent",
            "label": f"极宽松 (0x{clean} · 约 {int(round(expected_hashes))} 次哈希，不降智)",
            "degrade_risk": "low",
        }
    if val >= 0x010000:
        return {
            "difficulty_hex": clean,
            "numeric_value": val,
            "expected_hashes": expected_hashes,
            "tier": "good",
            "label": f"正常 (0x{clean} · 约 {int(round(expected_hashes))} 次哈希，低降智风险)",
            "degrade_risk": "low",
        }
    if val >= 0x001000:
        return {
            "difficulty_hex": clean,
            "numeric_value": val,
            "expected_hashes": expected_hashes,
            "tier": "warn",
            "label": f"风控偏紧 (0x{clean} · 约 {int(round(expected_hashes))} 次哈希，偶发验证)",
            "degrade_risk": "medium",
        }
    return {
        "difficulty_hex": clean,
        "numeric_value": val,
        "expected_hashes": expected_hashes,
        "tier": "high_risk",
        "label": f"高危降智信号 (0x{clean} · 约 {int(round(expected_hashes)):,} 次哈希！)",
        "degrade_risk": "high",
    }


async def _cf_trace(config: MonitorConfig, host: str) -> dict[str, Any]:
    try:
        async with create_async_client(config, channel="proxy", timeout=8.5) as client:
            r = await client.get(f"https://{host}/cdn-cgi/trace")
            if r.status_code == 200:
                kv = dict(line.split("=", 1) for line in r.text.splitlines() if "=" in line)
                return {
                    "host": host,
                    "ok": True,
                    "ip": kv.get("ip", "").strip(),
                    "loc": kv.get("loc", "").strip().upper(),
                    "colo": kv.get("colo", "").strip().upper(),
                    "warp": kv.get("warp", "").strip().lower(),
                }
            return {"host": host, "ok": False, "error": f"HTTP {r.status_code}"}
    except Exception as exc:
        return {"host": host, "ok": False, "error": type(exc).__name__}


async def _probe_openai_sentinel(config: MonitorConfig) -> dict[str, Any]:
    """Read public OpenAI Sentinel PoW difficulty & verification requirements (no solving/bypass)."""
    try:
        async with create_async_client(
            config,
            channel="proxy",
            timeout=10.0,
            headers={
                "oai-device-id": str(uuid.uuid4()),
                "Origin": "https://chatgpt.com",
                "Referer": "https://chatgpt.com/",
                "Accept": "*/*",
            },
        ) as client:
            r = await client.post(
                "https://chatgpt.com/backend-anon/sentinel/chat-requirements",
                json={"p": ""},
            )
            if r.status_code == 200:
                data = r.json()
                pow_obj = data.get("proofofwork") or {}
                ts_obj = data.get("turnstile") or {}
                pow_eval = grade_openai_pow_difficulty(pow_obj.get("difficulty"))
                return {
                    "ok": True,
                    "status_code": 200,
                    "persona": data.get("persona", ""),
                    "force_login": bool(data.get("force_login")),
                    "turnstile_required": bool(ts_obj.get("required")),
                    "pow_required": bool(pow_obj.get("required")),
                    "pow": pow_eval,
                }
            return {
                "ok": False,
                "status_code": r.status_code,
                "error": f"Sentinel 返回 HTTP {r.status_code}",
                "pow": grade_openai_pow_difficulty(None),
            }
    except Exception as exc:
        return {
            "ok": False,
            "status_code": None,
            "error": f"探测异常 ({type(exc).__name__})",
            "pow": grade_openai_pow_difficulty(None),
        }


async def _probe_google_official_geo(config: MonitorConfig) -> dict[str, Any]:
    """Verify Google's own authoritative geolocation (used by Antigravity & Gemini) + CAPTCHA risk."""
    async def _terms() -> dict[str, Any]:
        try:
            async with create_async_client(
                config,
                channel="proxy",
                timeout=9.0,
                follow_redirects=True,
                headers={"Accept-Language": "en-US,en;q=0.9"},
            ) as client:
                r = await client.get("https://policies.google.com/terms?hl=en")
                text = r.text
                m = re.search(r"Country version:\s*</[^>]+>\s*([^<\n]+)|Country version:\s*([^<\n]+)", text)
                country = ""
                if m:
                    country = (m.group(1) or m.group(2) or "").strip()
                else:
                    idx = text.find("Country version")
                    if idx >= 0:
                        cleaned = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text[idx : idx + 120])).strip()
                        m2 = re.search(r"Country version:\s*([A-Za-z &\-]+?)(?:\s+What|\s+Effective|$)", cleaned)
                        if m2:
                            country = m2.group(1).strip()
                return {"ok": r.status_code == 200, "country_version": country}
        except Exception as exc:
            return {"ok": False, "country_version": "", "error": type(exc).__name__}

    async def _youtube_gl() -> str:
        try:
            async with create_async_client(
                config,
                channel="proxy",
                timeout=9.0,
                follow_redirects=True,
                headers={"Accept-Language": "en-US,en;q=0.9"},
            ) as client:
                r = await client.get("https://www.youtube.com/premium")
                m = re.search(r'"INNERTUBE_CONTEXT_GL"\s*:\s*"([A-Z]{2})"', r.text[:120000])
                return m.group(1) if m else ""
        except Exception:
            return ""

    async def _google_captcha() -> dict[str, Any]:
        try:
            async with create_async_client(
                config,
                channel="proxy",
                timeout=9.0,
                follow_redirects=True,
                headers={"Accept-Language": "en-US,en;q=0.9"},
            ) as client:
                r = await client.get("https://www.google.com/search?q=cloud+computing&hl=en")
                final_url = str(r.url)
                captcha = ("/sorry/" in final_url) or ("unusual traffic" in r.text[:20000].lower())
                return {"ok": r.status_code == 200 and not captcha, "captcha": captcha}
        except Exception as exc:
            return {"ok": False, "captcha": False, "error": type(exc).__name__}

    async def _gemini_check() -> bool:
        try:
            async with create_async_client(
                config,
                channel="proxy",
                timeout=9.0,
                follow_redirects=True,
                headers={"Accept-Language": "en-US,en;q=0.9"},
            ) as client:
                r = await client.get("https://gemini.google.com/app")
                if "faq#regions" in str(r.url) or "isn't currently supported" in r.text[:20000].lower():
                    return False
                return r.status_code == 200
        except Exception:
            return False

    terms, yt_gl, cap, gem_ok = await asyncio.gather(_terms(), _youtube_gl(), _google_captcha(), _gemini_check())
    cv = terms.get("country_version") or ""
    is_us = ("united states" in cv.lower()) or (yt_gl == "US")
    is_cn = ("china" in cv.lower() and "hong kong" not in cv.lower() and "taiwan" not in cv.lower()) or (yt_gl == "CN")

    return {
        "country_version": cv or (yt_gl or "未知"),
        "youtube_gl": yt_gl,
        "google_captcha": bool(cap.get("captcha")),
        "gemini_ok": gem_ok,
        "is_us": is_us,
        "is_sent_to_cn": is_cn,
    }


async def _probe_anthropic_api(config: MonitorConfig) -> dict[str, Any]:
    try:
        async with create_async_client(config, channel="proxy", timeout=9.0, follow_redirects=False) as client:
            r = await client.get("https://api.anthropic.com/v1/messages")
            # 400/401/405 means Anthropic API accepted connection cleanly (just needs POST + x-api-key)
            ok = r.status_code in (200, 400, 401, 405)
            return {"ok": ok, "status_code": r.status_code}
    except Exception as exc:
        return {"ok": False, "status_code": None, "error": type(exc).__name__}


def _score_to_grade(score: int) -> str:
    if score >= 92:
        return "S"
    if score >= 80:
        return "A"
    if score >= 65:
        return "B"
    if score >= 45:
        return "C"
    return "D"


async def run_ai_readiness_audit(config: MonitorConfig) -> dict[str, Any]:
    """Run comprehensive AI platform readiness, anti-degrade, and anti-ban audit."""
    ts = utc_now_iso()

    # Step 1: Concurrent probes across OpenAI (3 domains), Claude (4 domains), Google/Antigravity, and IPv4/IPv6
    (
        oai_chat,
        oai_auth,
        oai_api,
        cl_web,
        cl_platform,
        cl_api,
        cl_console,
        sentinel,
        google_geo,
        anthropic_api,
        quick_v4,
        ipv6,
    ) = await asyncio.gather(
        _cf_trace(config, "chatgpt.com"),
        _cf_trace(config, "auth.openai.com"),
        _cf_trace(config, "api.openai.com"),
        _cf_trace(config, "claude.ai"),
        _cf_trace(config, "platform.claude.com"),
        _cf_trace(config, "api.anthropic.com"),
        _cf_trace(config, "console.anthropic.com"),
        _probe_openai_sentinel(config),
        _probe_google_official_geo(config),
        _probe_anthropic_api(config),
        quick_exit_ip_check(config),
        _get_proxy_ipv6(config),
    )

    openai_traces = [oai_chat, oai_auth, oai_api]
    claude_traces = [cl_web, cl_platform, cl_api, cl_console]

    openai_ips = sorted({t["ip"] for t in openai_traces if t.get("ok") and t.get("ip")})
    claude_ips = sorted({t["ip"] for t in claude_traces if t.get("ok") and t.get("ip")})
    primary_oai_ip = openai_ips[0] if openai_ips else quick_v4.get("proxy_ipv4")
    primary_cl_ip = claude_ips[0] if claude_ips else quick_v4.get("proxy_ipv4")

    # Step 2: Inspect actual exit IP profiles (Scamalytics + Geo/ASN) for OpenAI IP, Claude IP, IPv6,
    # PLUS full 4-database authoritative check (AbuseIPDB + IPQS + IPinfo) on Claude's ACTUAL exit IP!
    unique_v4_to_check = list(dict.fromkeys(ip for ip in (primary_oai_ip, primary_cl_ip) if ip))
    geo_tasks = {ip: _fetch_ip_api_com(config, ip) for ip in unique_v4_to_check}
    scam_tasks = {ip: _fetch_scamalytics(config, ip) for ip in unique_v4_to_check}
    ipv6_geo_task = _fetch_ip_api_com(config, ipv6) if ipv6 else asyncio.sleep(0, result=None)
    cl_abuse_task = _fetch_abuseipdb(config, primary_cl_ip) if primary_cl_ip else asyncio.sleep(0, result={"status": "no_key"})
    cl_ipqs_task = _fetch_ipqs(config, primary_cl_ip) if primary_cl_ip else asyncio.sleep(0, result={"status": "no_key"})
    cl_ipinfo_task = _fetch_ipinfo(config, primary_cl_ip) if primary_cl_ip else asyncio.sleep(0, result={"status": "error"})

    gathered = await asyncio.gather(
        *geo_tasks.values(),
        *scam_tasks.values(),
        ipv6_geo_task,
        cl_abuse_task,
        cl_ipqs_task,
        cl_ipinfo_task,
    )
    n = len(unique_v4_to_check)
    ip_geos = dict(zip(unique_v4_to_check, gathered[:n]))
    ip_scams = dict(zip(unique_v4_to_check, gathered[n : 2 * n]))
    ipv6_geo = gathered[2 * n]
    cl_abuse_env = gathered[2 * n + 1]
    cl_ipqs_env = gathered[2 * n + 2]
    cl_ipinfo_env = gathered[2 * n + 3]

    # ---------- Evaluate Dual-Stack IPv4 vs IPv6 Consistency ----------
    v4_geo = ip_geos.get(primary_oai_ip or "") or {}
    dual_stack: dict[str, Any] = {
        "has_ipv6": bool(ipv6),
        "ipv4": primary_oai_ip,
        "ipv6": ipv6,
        "consistent": True,
        "summary": "仅启用 IPv4（无双栈偏移风险）",
    }
    if ipv6 and ipv6_geo:
        v4_cc = str(v4_geo.get("countryCode") or "").upper()
        v6_cc = str(ipv6_geo.get("countryCode") or "").upper()
        v4_asn = str(v4_geo.get("as") or "").split(" ")[0]
        v6_asn = str(ipv6_geo.get("as") or "").split(" ")[0]
        v6_city = ipv6_geo.get("city") or ""
        v4_city = v4_geo.get("city") or ""
        same_cc = bool(v4_cc and v6_cc and v4_cc == v6_cc)
        same_asn = bool(v4_asn and v6_asn and v4_asn == v6_asn)
        dual_stack.update(
            {
                "ipv4_country": v4_cc,
                "ipv6_country": v6_cc,
                "ipv4_asn": v4_asn,
                "ipv6_asn": v6_asn,
                "ipv4_city": v4_city,
                "ipv6_city": v6_city,
                "consistent": same_cc and same_asn,
                "summary": (
                    f"双栈完全一致（IPv4 与 IPv6 均在 {v6_cc} · {v6_city} · {v6_asn}）"
                    if (same_cc and same_asn)
                    else f"⚠️ 双栈归属不一致（IPv4: {v4_cc}/{v4_asn} vs IPv6: {v6_cc}/{v6_asn}，Google 优先走 IPv6 易触发风控）"
                ),
            }
        )

    # ---------- 1. ChatGPT / OpenAI Anti-Degrade Assessment ----------
    oai_score = 100
    oai_notes: list[str] = []
    oai_same_ip = len(openai_ips) == 1
    oai_loc = next((t.get("loc") for t in openai_traces if t.get("ok") and t.get("loc")), "")
    oai_colo = next((t.get("colo") for t in openai_traces if t.get("ok") and t.get("colo")), "")
    oai_warp = any(t.get("warp") == "on" for t in openai_traces if t.get("ok"))
    oai_scam = ip_scams.get(primary_oai_ip or "") or {}
    oai_geo = ip_geos.get(primary_oai_ip or "") or {}
    oai_is_dc = bool(oai_geo.get("hosting")) or bool((oai_scam.get("proxies") or {}).get("server"))
    pow_info = sentinel.get("pow") or {}

    if not openai_ips:
        oai_score = 0
        oai_notes.append("无法连通 ChatGPT / OpenAI 边缘节点")
    else:
        if not oai_same_ip:
            oai_score -= 22
            oai_notes.append(f"⚠️ OpenAI 主站/登录/API 出口不一致（{', '.join(openai_ips)}），极易触发风控")
        else:
            oai_notes.append(f"OpenAI 三域统一出口 {primary_oai_ip}（CF {oai_loc}/{oai_colo}）")

        if oai_loc in ("CN", "HK", "MO", "RU"):
            oai_score -= 60
            oai_notes.append(f"所在地区 {oai_loc} 不受 OpenAI 支持")
        elif oai_loc == "US" and oai_colo in US_CF_COLOS:
            oai_notes.append(f"落地美国本地边缘节点（{oai_colo}），无跨区绕路")

        if oai_warp:
            oai_score -= 25
            oai_notes.append("⚠️ 检测到 Cloudflare WARP 出口，ChatGPT 极易降智")

        pow_tier = pow_info.get("tier")
        if pow_tier == "excellent":
            oai_notes.append(f"Sentinel 算力难度 {pow_info.get('label')} — 满血不降智")
        elif pow_tier == "good":
            oai_score -= 5
            oai_notes.append(f"Sentinel 算力难度 {pow_info.get('label')}")
        elif pow_tier == "warn":
            oai_score -= 18
            oai_notes.append(f"Sentinel 算力难度偏高：{pow_info.get('label')}")
        elif pow_tier == "high_risk":
            oai_score -= 40
            oai_notes.append(f"⚠️ 检测到高危降智难度：{pow_info.get('label')}")

        if oai_is_dc:
            oai_score -= 6
            oai_notes.append("出口为机房 IP（独享低风险机房通常不影响已登录 Plus/Pro 正常使用，但免登录会触发 Turnstile）")
        if oai_scam.get("status") == "ok" and (oai_scam.get("score") or 0) >= 25:
            oai_score -= min(30, int(oai_scam["score"] * 0.4))
            oai_notes.append(f"Scamalytics 风险分偏高 ({oai_scam['score']}/100)")

    oai_score = max(0, min(100, oai_score))

    # ---------- 2. Claude / Anthropic Exit Consistency Assessment ----------
    cl_score = 100
    cl_notes: list[str] = []
    cl_same_ip = len(claude_ips) == 1
    cl_loc = next((t.get("loc") for t in claude_traces if t.get("ok") and t.get("loc")), "")
    cl_colo = next((t.get("colo") for t in claude_traces if t.get("ok") and t.get("colo")), "")
    cl_warp = any(t.get("warp") == "on" for t in claude_traces if t.get("ok"))
    cl_scam = ip_scams.get(primary_cl_ip or "") or {}
    cl_geo = ip_geos.get(primary_cl_ip or "") or {}
    cl_ipinfo_ok = cl_ipinfo_env if isinstance(cl_ipinfo_env, dict) and cl_ipinfo_env.get("status") == "ok" else None
    cl_abuse_ok = cl_abuse_env if isinstance(cl_abuse_env, dict) and cl_abuse_env.get("status") == "ok" else None
    cl_ipqs_ok = cl_ipqs_env if isinstance(cl_ipqs_env, dict) and cl_ipqs_env.get("status") == "ok" else None

    cl_timezone = (
        (cl_ipinfo_ok or {}).get("timezone")
        or cl_geo.get("timezone")
        or ("America/New_York" if cl_colo in ("EWR", "IAD", "BOS", "MIA", "ATL") else "")
    )
    cl_city = (cl_ipinfo_ok or {}).get("city") or cl_geo.get("city") or ""
    cl_region = (cl_ipinfo_ok or {}).get("region") or cl_geo.get("regionName") or ""
    cl_is_dc = bool(cl_geo.get("hosting")) or bool((cl_scam.get("proxies") or {}).get("server"))

    if not claude_ips:
        cl_score = 0
        cl_notes.append("无法连通 Claude / Anthropic 节点")
    else:
        if not cl_same_ip:
            cl_score -= 28
            cl_notes.append(f"⚠️ Claude 四域出口分裂（{', '.join(claude_ips)}），存在跨节点出口不一致。")
        else:
            cl_notes.append(f"Claude 四域（含 platform.claude.com）统一出口 {primary_cl_ip}（CF {cl_loc}/{cl_colo}）")

        if cl_loc in ("CN", "HK", "MO", "RU"):
            cl_score -= 65
            cl_notes.append(f"地区 {cl_loc} 属于 Anthropic 封禁区")
        if cl_warp:
            cl_score -= 30
            cl_notes.append("⚠️ 检测到 WARP 出口，Claude 封号率极高")
        if not anthropic_api.get("ok"):
            cl_score -= 20
            cl_notes.append(f"Anthropic API 异常（HTTP {anthropic_api.get('status_code')}）")

        if not cl_is_dc:
            cl_notes.append(f"出口属于非机房 ISP 网络（{cl_geo.get('isp') or cl_scam.get('org') or 'ISP'}），对 Claude 账号极度友好")
        else:
            cl_score -= 10
            cl_notes.append("出口为机房 IP：请确保为独享静态且不要频繁切换节点")

        if cl_scam.get("status") == "ok":
            sc = int(cl_scam.get("score") or 0)
            if sc == 0:
                cl_notes.append("Scamalytics 0/100（零风控）")
            elif sc < 25:
                cl_score -= 3
                cl_notes.append(f"Scamalytics {sc}/100（低风险）")
            else:
                cl_score -= min(35, int(sc * 0.45))
                cl_notes.append(f"⚠️ Scamalytics {sc}/100（风险偏高）")

        if cl_abuse_ok:
            ab = int(cl_abuse_ok.get("abuseConfidenceScore") or 0)
            if ab > 0:
                cl_score -= min(25, int(ab * 0.35))
                cl_notes.append(f"⚠️ AbuseIPDB 滥用置信度 {ab}%（90天举报 {cl_abuse_ok.get('totalReports', 0)} 次）")
            else:
                cl_notes.append("AbuseIPDB 0% 举报（完全清白）")

        if cl_ipqs_ok:
            fq = int(cl_ipqs_ok.get("fraud_score") or 0)
            if fq >= 50 or cl_ipqs_ok.get("recent_abuse"):
                cl_score -= min(30, int(fq * 0.35))
                cl_notes.append(f"⚠️ IPQS Fraud Score {fq}/100（{'存在近期滥用' if cl_ipqs_ok.get('recent_abuse') else '风险偏高'}）")
            else:
                cl_notes.append(f"IPQS Fraud Score {fq}/100（{cl_ipqs_ok.get('connection_type') or '低风险'}）")

    cl_score = max(0, min(100, cl_score))

    # ---------- 3. Google / Antigravity (反重力) / Gemini Assessment ----------
    gg_score = 100
    gg_notes: list[str] = []

    if google_geo.get("is_sent_to_cn"):
        gg_score -= 55
        gg_notes.append(f"⚠️ Google 官方地理库将此 IP 识别为 CN（已送中，反重力/Gemini 极易受限）")
    elif google_geo.get("is_us"):
        gg_notes.append(f"Google 官方条款认定的地区：{google_geo.get('country_version')}（YouTube GL: {google_geo.get('youtube_gl') or 'US'}）— 100% 真实美国归属")
    else:
        gg_score -= 12
        gg_notes.append(f"Google 官方归属：{google_geo.get('country_version')}（非美国区）")

    if google_geo.get("google_captcha"):
        gg_score -= 28
        gg_notes.append("⚠️ Google 搜索触发人机验证（IP 段信誉较差）")
    else:
        gg_notes.append("Google 搜索直通零验证码，IP 信誉干净")

    if not google_geo.get("gemini_ok"):
        gg_score -= 22
        gg_notes.append("⚠️ Gemini 页面受地区限制或不可达")
    else:
        gg_notes.append("Gemini 服务正常解锁")

    if not dual_stack["consistent"]:
        gg_score -= 22
        gg_notes.append(dual_stack["summary"])
    else:
        gg_notes.append(dual_stack["summary"])

    gg_score = max(0, min(100, gg_score))

    # ---------- 4. Overall AI Authenticity & Cross-Platform Split Warning ----------
    overall_score = int(round((oai_score + cl_score + gg_score) / 3.0))
    cross_platform_split = bool(primary_oai_ip and primary_cl_ip and primary_oai_ip != primary_cl_ip)

    us_checks = [
        {"name": "OpenAI / CF Edge", "value": f"{oai_loc or '--'} ({oai_colo or '--'})", "pass": oai_loc == "US"},
        {"name": "Claude / CF Edge", "value": f"{cl_loc or '--'} ({cl_colo or '--'})", "pass": cl_loc == "US"},
        {"name": "Google 官方条款库", "value": google_geo.get("country_version") or "--", "pass": bool(google_geo.get("is_us"))},
        {"name": "YouTube / Google GL", "value": google_geo.get("youtube_gl") or "--", "pass": google_geo.get("youtube_gl") == "US"},
        {"name": "OpenAI PoW 防降智", "value": f"0x{pow_info['difficulty_hex']}" if pow_info.get("difficulty_hex") else "--", "pass": pow_info.get("tier") in ("excellent", "good")},
        {"name": "IPv4/IPv6 双栈一致", "value": "一致" if dual_stack["consistent"] else "不一致", "pass": bool(dual_stack["consistent"])},
    ]

    safety_tips = []
    if cross_platform_split:
        safety_tips.append(
            f"检测到跨平台分流：OpenAI 走 {primary_oai_ip}，Claude 走 {primary_cl_ip}。各平台内部三域均已一致，但如果用「Google 账号一键登录 Claude」，请注意 OAuth 跳转期间 IP 归属州不同，建议优先邮箱登录或将两者统一至更优质的 ISP 节点（{primary_cl_ip}）。"
        )
    safety_tips.append("IP 纯净只是防封号的第一关：长期固定同一静态出口、避免多人共用、保持付款卡/账单地区一致、并在浏览器关闭 WebRTC 泄露同样关键。")

    return {
        "ts": ts,
        "overall_score": overall_score,
        "overall_grade": _score_to_grade(overall_score),
        "cross_platform_split": cross_platform_split,
        "us_authenticity": us_checks,
        "dual_stack": dual_stack,
        "openai": {
            "score": oai_score,
            "grade": _score_to_grade(oai_score),
            "exit_ip": primary_oai_ip,
            "all_ips": openai_ips,
            "same_ip": oai_same_ip,
            "loc": oai_loc,
            "colo": oai_colo,
            "warp": oai_warp,
            "is_datacenter": oai_is_dc,
            "scamalytics_score": oai_scam.get("score") if oai_scam.get("status") == "ok" else None,
            "sentinel": sentinel,
            "traces": openai_traces,
            "notes": oai_notes,
        },
        "claude": {
            "score": cl_score,
            "grade": _score_to_grade(cl_score),
            "exit_ip": primary_cl_ip,
            "all_ips": claude_ips,
            "same_ip": cl_same_ip,
            "loc": cl_loc,
            "colo": cl_colo,
            "city": cl_city,
            "region": cl_region,
            "timezone": cl_timezone,
            "warp": cl_warp,
            "is_datacenter": cl_is_dc,
            "isp": cl_geo.get("isp") or cl_scam.get("org") or (cl_ipinfo_ok or {}).get("org") or "",
            "scamalytics_score": cl_scam.get("score") if cl_scam.get("status") == "ok" else None,
            "authoritative": {
                "scamalytics": {k: v for k, v in cl_scam.items() if k != "data"} if isinstance(cl_scam, dict) else {},
                "abuseipdb": {k: v for k, v in cl_abuse_env.items() if k != "data"} if isinstance(cl_abuse_env, dict) else {},
                "ipqs": {k: v for k, v in cl_ipqs_env.items() if k != "data"} if isinstance(cl_ipqs_env, dict) else {},
                "ipinfo": {k: v for k, v in cl_ipinfo_env.items() if k != "data"} if isinstance(cl_ipinfo_env, dict) else {},
            },
            "api_ok": bool(anthropic_api.get("ok")),
            "traces": claude_traces,
            "notes": cl_notes,
        },
        "google_ai": {
            "score": gg_score,
            "grade": _score_to_grade(gg_score),
            "exit_ip": primary_oai_ip,
            "country_version": google_geo.get("country_version"),
            "youtube_gl": google_geo.get("youtube_gl"),
            "google_captcha": google_geo.get("google_captcha"),
            "gemini_ok": google_geo.get("gemini_ok"),
            "is_sent_to_cn": google_geo.get("is_sent_to_cn"),
            "notes": gg_notes,
        },
        "safety_tips": safety_tips,
    }
