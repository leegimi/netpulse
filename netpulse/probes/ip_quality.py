"""Multi-source IP quality, purity, native/broadcast, DNSBL blacklist & drift detector."""

from __future__ import annotations

import asyncio
import ipaddress
import re
from typing import Any

from ..config import MonitorConfig
from ..db import utc_now_iso
from ..http_client import create_async_client

DNSBL_ZONES: list[dict[str, str]] = [
    {"id": "spamhaus", "name": "Spamhaus ZEN", "zone": "zen.spamhaus.org"},
    {"id": "spamcop", "name": "SpamCop", "zone": "bl.spamcop.net"},
    {"id": "barracuda", "name": "Barracuda", "zone": "b.barracudacentral.org"},
    {"id": "dronebl", "name": "DroneBL", "zone": "dnsbl.dronebl.org"},
    {"id": "uceprotect", "name": "UCEPROTECT L1", "zone": "dnsbl-1.uceprotect.net"},
    {"id": "psbl", "name": "PSBL", "zone": "psbl.surriel.com"},
    {"id": "s5h", "name": "S5H All", "zone": "all.s5h.net"},
    {"id": "manitu", "name": "Manitu IX", "zone": "ix.dnsbl.manitu.net"},
]

IP_TYPE_LABELS: dict[str, str] = {
    "residential": "双 ISP 住宅家宽",
    "isp": "ISP 宽带 / 住宅",
    "mobile": "移动蜂窝网络",
    "business": "商业宽带",
    "education": "教育 / 科研网",
    "government": "政府机构网",
    "hosting": "机房托管 (IDC)",
    "proxy": "代理 / VPN 出口",
    "unknown": "未知类型",
}


def _is_valid_ipv4(val: str | None) -> bool:
    if not val:
        return False
    try:
        return isinstance(ipaddress.ip_address(val.strip()), ipaddress.IPv4Address)
    except ValueError:
        return False


def _is_valid_ipv6(val: str | None) -> bool:
    if not val:
        return False
    try:
        return isinstance(ipaddress.ip_address(val.strip()), ipaddress.IPv6Address)
    except ValueError:
        return False


def _parse_abuser_score(raw: Any) -> float | None:
    """Parse ipapi.is abuser_score strings like '0.0012 (Low)' into float."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    m = re.search(r"([0-9]+(?:\.[0-9]+)?)", str(raw))
    return float(m.group(1)) if m else None


async def quick_exit_ip_check(config: MonitorConfig) -> dict[str, Any]:
    """Ultra-lightweight exit IPv4 & Cloudflare POP discovery for frequent drift monitoring."""
    async with create_async_client(config, channel="proxy", timeout=7.0) as client:
        # Try Cloudflare trace first (gives IP + colo + loc in one tiny request)
        try:
            r = await client.get("https://1.1.1.1/cdn-cgi/trace")
            if r.status_code == 200:
                parsed: dict[str, str] = {}
                for line in r.text.splitlines():
                    if "=" in line:
                        k, v = line.split("=", 1)
                        parsed[k.strip()] = v.strip()
                ip_val = parsed.get("ip", "")
                if _is_valid_ipv4(ip_val):
                    return {
                        "proxy_ipv4": ip_val,
                        "cf_colo": parsed.get("colo"),
                        "cf_loc": parsed.get("loc"),
                        "warp": parsed.get("warp"),
                    }
        except Exception:
            pass

        for url in ("https://api4.ipify.org?format=json", "https://api-ipv4.ip.sb/ip", "https://ipv4.icanhazip.com"):
            try:
                r = await client.get(url)
                if r.status_code == 200:
                    text = r.text.strip()
                    if text.startswith("{"):
                        ip_val = str(r.json().get("ip", "")).strip()
                    else:
                        ip_val = text.splitlines()[0].strip()
                    if _is_valid_ipv4(ip_val):
                        return {"proxy_ipv4": ip_val, "cf_colo": None, "cf_loc": None, "warp": None}
            except Exception:
                continue

    return {"proxy_ipv4": None, "cf_colo": None, "cf_loc": None, "warp": None}


async def _get_proxy_ipv6(config: MonitorConfig) -> str | None:
    """
    Detect proxy IPv6 exit using api6.ipify.org (same domain family as IPv4 check)
    so rule-based proxies never fall back to a different domain/proxy group and report a mismatched ASN.
    """
    async with create_async_client(config, channel="proxy", timeout=4.5) as client:
        try:
            r = await client.get("https://api6.ipify.org?format=json")
            if r.status_code == 200:
                text = r.text.strip()
                ip_val = str(r.json().get("ip", "")).strip() if text.startswith("{") else text.splitlines()[0].strip()
                if _is_valid_ipv6(ip_val):
                    return ip_val
        except Exception:
            pass
    return None


async def _get_direct_ip_info(config: MonitorConfig) -> dict[str, Any]:
    """Fetch local direct exit IP & ISP bypassing proxy (concurrent domestic + global lookup)."""
    async def _from_baidu() -> dict[str, Any] | None:
        try:
            async with create_async_client(config, channel="direct", timeout=4.5) as client:
                r = await client.get("https://qifu-api.baidubce.com/ip/local/geo/v1/district")
                if r.status_code == 200:
                    d = r.json()
                    ip_val = d.get("ip")
                    info = d.get("data") or {}
                    if _is_valid_ipv4(ip_val):
                        country_str = str(info.get("country") or "")
                        return {
                            "ip": ip_val,
                            "country": country_str,
                            "country_code": "CN" if ("中国" in country_str or "China" in country_str) else "",
                            "city": str(info.get("city") or info.get("prov") or ""),
                            "isp": str(info.get("isp") or info.get("owner") or ""),
                            "asn": "",
                        }
        except Exception:
            return None
        return None

    async def _from_ipip() -> dict[str, Any] | None:
        try:
            async with create_async_client(config, channel="direct", timeout=4.5) as client:
                r = await client.get("https://myip.ipip.net/")
                if r.status_code == 200:
                    m = re.search(r"(\d{1,3}(?:\.\d{1,3}){3})", r.text)
                    if m and _is_valid_ipv4(m.group(1)):
                        ip_val = m.group(1)
                        loc_m = re.search(r"来自于[：:]\s*(.+)", r.text)
                        loc_txt = loc_m.group(1).strip() if loc_m else ""
                        parts = loc_txt.split()
                        return {
                            "ip": ip_val,
                            "country": parts[0] if len(parts) > 0 else "",
                            "country_code": "CN" if ("中国" in loc_txt) else "",
                            "city": parts[2] if len(parts) > 2 else (parts[1] if len(parts) > 1 else ""),
                            "isp": parts[-1] if len(parts) > 1 else "",
                            "asn": "",
                        }
        except Exception:
            return None
        return None

    async def _from_ip_api() -> dict[str, Any] | None:
        try:
            async with create_async_client(config, channel="direct", timeout=4.5) as client:
                r = await client.get(
                    "http://ip-api.com/json/?fields=status,country,countryCode,regionName,city,isp,org,as,query"
                )
                if r.status_code == 200:
                    d = r.json()
                    if d.get("status") == "success" and _is_valid_ipv4(d.get("query")):
                        return {
                            "ip": d.get("query"),
                            "country": d.get("country"),
                            "country_code": d.get("countryCode"),
                            "city": d.get("city"),
                            "isp": d.get("isp") or d.get("org"),
                            "asn": d.get("as"),
                        }
        except Exception:
            return None
        return None

    res_baidu, res_ipip, res_ipapi = await asyncio.gather(_from_baidu(), _from_ipip(), _from_ip_api())
    for item in (res_baidu, res_ipapi, res_ipip):
        if item:
            return item
    return {"ip": None, "country": None, "country_code": None, "city": None, "isp": None, "asn": None}


async def _fetch_ipapi_is(config: MonitorConfig, ip: str) -> dict[str, Any] | None:
    try:
        async with create_async_client(
            config,
            channel="proxy",
            timeout=9.0,
            headers={"Accept": "application/json"},
        ) as client:
            r = await client.get(f"https://api.ipapi.is/?q={ip}")
            if r.status_code == 200:
                data = r.json()
                if isinstance(data, dict) and data.get("ip"):
                    return data
    except Exception:
        pass
    return None


async def _fetch_ipquery(config: MonitorConfig, ip: str) -> dict[str, Any] | None:
    """Free, no-key IP risk/datacenter/proxy/VPN intelligence API (api.ipquery.io)."""
    try:
        async with create_async_client(
            config,
            channel="proxy",
            timeout=9.0,
            headers={"Accept": "application/json"},
        ) as client:
            r = await client.get(f"https://api.ipquery.io/{ip}")
            if r.status_code == 200:
                data = r.json()
                if isinstance(data, dict) and data.get("ip"):
                    return data
    except Exception:
        pass
    return None


async def _fetch_ip_api_com(config: MonitorConfig, ip: str) -> dict[str, Any] | None:
    try:
        async with create_async_client(config, channel="proxy", timeout=8.0) as client:
            r = await client.get(
                f"http://ip-api.com/json/{ip}"
                "?fields=status,message,country,countryCode,regionName,city,timezone,isp,org,as,asname,reverse,mobile,proxy,hosting,query"
            )
            if r.status_code == 200:
                data = r.json()
                if data.get("status") == "success":
                    return data
    except Exception:
        pass
    return None


async def _fetch_ipwhois(config: MonitorConfig, ip: str) -> dict[str, Any] | None:
    try:
        async with create_async_client(config, channel="proxy", timeout=8.0) as client:
            r = await client.get(f"https://ipwho.is/{ip}")
            if r.status_code == 200:
                data = r.json()
                if data.get("success"):
                    return data
    except Exception:
        pass
    return None


async def _fetch_ipinfo(config: MonitorConfig, ip: str) -> dict[str, Any]:
    """Query IPinfo (uses official token when configured; falls back to free public endpoint)."""
    token = config.ipinfo_token.strip()
    url = f"https://ipinfo.io/{ip}/json" + (f"?token={token}" if token else "")
    try:
        async with create_async_client(
            config,
            channel="proxy",
            timeout=9.0,
            headers={"Accept": "application/json", "User-Agent": "NetPulse/1.0"},
        ) as client:
            r = await client.get(url)
            if r.status_code == 200:
                data = r.json()
                if isinstance(data, dict) and data.get("ip"):
                    return {
                        "status": "ok",
                        "mode": "api" if token else "public",
                        "data": data,
                        "ip": data.get("ip"),
                        "country": data.get("country"),
                        "region": data.get("region"),
                        "city": data.get("city"),
                        "org": data.get("org"),
                        "hostname": data.get("hostname"),
                        "timezone": data.get("timezone"),
                        "privacy": data.get("privacy") if isinstance(data.get("privacy"), dict) else None,
                        "company": data.get("company") if isinstance(data.get("company"), dict) else None,
                    }
            if r.status_code == 429:
                return {"status": "rate_limited", "mode": "api" if token else "public", "message": "公开接口限流 (HTTP 429)，填免费 IPinfo Token 即可解除"}
            if r.status_code in (401, 403):
                return {"status": "auth_error", "mode": "api", "message": f"IPinfo Token 无效或无权限 (HTTP {r.status_code})"}
            return {"status": "error", "mode": "api" if token else "public", "message": f"HTTP {r.status_code}"}
    except Exception as exc:
        return {"status": "error", "mode": "api" if token else "public", "message": f"请求超时或失败 ({type(exc).__name__})"}


async def _fetch_scamalytics(config: MonitorConfig, ip: str) -> dict[str, Any]:
    """
    Query Scamalytics fraud score & proxy/blacklist details.
    - Uses official Scamalytics API v3 if username + api_key are configured.
    - Automatically falls back to Scamalytics public lookup page (no API key required).
    """
    user = config.scamalytics_username.strip()
    key = config.scamalytics_api_key.strip()

    if user and key:
        api_url = f"https://api11.scamalytics.com/v3/{user}?key={key}&ip={ip}"
        try:
            async with create_async_client(config, channel="proxy", timeout=10.0) as client:
                r = await client.get(api_url)
                if r.status_code == 200:
                    raw = r.json()
                    if raw.get("status") == "ok" or "score" in raw or "scamalytics" in raw:
                        sc = raw.get("scamalytics") if isinstance(raw.get("scamalytics"), dict) else raw
                        score_raw = sc.get("scamalytics_score", sc.get("score"))
                        risk_raw = sc.get("scamalytics_risk", sc.get("risk", ""))
                        proxy_obj = sc.get("scamalytics_proxy") if isinstance(sc.get("scamalytics_proxy"), dict) else {}
                        score_val = int(score_raw) if score_raw is not None else None
                        return {
                            "status": "ok",
                            "mode": "api",
                            "score": score_val,
                            "risk": str(risk_raw or "").lower(),
                            "is_blacklisted_external": bool(sc.get("is_blacklisted_external", False)),
                            "proxies": {
                                "vpn": bool(proxy_obj.get("is_vpn")),
                                "tor": bool(proxy_obj.get("is_tor")),
                                "server": bool(proxy_obj.get("is_server") or proxy_obj.get("is_datacenter")),
                                "public_proxy": bool(proxy_obj.get("is_public_proxy")),
                                "web_proxy": bool(proxy_obj.get("is_web_proxy")),
                                "robot": bool(proxy_obj.get("is_google") or proxy_obj.get("is_robot")),
                            },
                            "external_blacklists": {},
                            "org": sc.get("org") or sc.get("isp_name") or "",
                            "asn": str(sc.get("asn") or ""),
                            "url": f"https://scamalytics.com/ip/{ip}",
                        }
                    if raw.get("status") == "error":
                        err_msg = str(raw.get("error") or "API 返回错误")
                        if "key" in err_msg.lower() or "auth" in err_msg.lower() or "user" in err_msg.lower():
                            return {"status": "auth_error", "mode": "api", "message": f"Scamalytics Key/用户名错误: {err_msg}", "url": f"https://scamalytics.com/ip/{ip}"}
                elif r.status_code in (401, 403):
                    return {"status": "auth_error", "mode": "api", "message": f"Scamalytics API 认证失败 (HTTP {r.status_code})", "url": f"https://scamalytics.com/ip/{ip}"}
        except Exception:
            pass  # Fall back to public lookup seamlessly

    # Public real-time Scamalytics lookup (no key required)
    pub_url = f"https://scamalytics.com/ip/{ip}"
    try:
        async with create_async_client(config, channel="proxy", timeout=11.0) as client:
            r = await client.get(pub_url)
            if r.status_code == 200:
                html = r.text
                score_val: int | None = None
                risk_val = ""
                is_bl_ext = False

                m_pre = re.search(r"<pre[^>]*>(.*?)</pre>", html, re.S)
                if m_pre:
                    pre = m_pre.group(1)
                    ms = re.search(r'"score"\s*:\s*"?(\d+)"?', pre)
                    mr = re.search(r'"risk"\s*:\s*"([^"]+)"', pre)
                    mb = re.search(r'"is_blacklisted_external"\s*:\s*(true|false)', pre, re.I)
                    if ms:
                        score_val = int(ms.group(1))
                    if mr:
                        risk_val = mr.group(1).strip().lower()
                    if mb:
                        is_bl_ext = mb.group(1).lower() == "true"

                if score_val is None:
                    ms2 = re.search(r"Fraud Score:\s*(\d+)", html)
                    if ms2:
                        score_val = int(ms2.group(1))

                if score_val is not None:
                    table_kv: dict[str, str] = {}
                    for k_raw, v_raw in re.findall(r"<th[^>]*>(.*?)</th>\s*<td[^>]*>(.*?)</td>", html, re.S):
                        k = re.sub(r"<[^>]+>", "", k_raw).strip()
                        v = re.sub(r"<[^>]+>", "", v_raw).strip()
                        if k:
                            table_kv[k.lower()] = v

                    def _yes(field_key: str) -> bool:
                        return table_kv.get(field_key, "").strip().lower() == "yes"

                    ext_bl = {}
                    for bl_name in ("firehol", "ip2proxylite", "ipsum", "spamhaus", "x4bnet spambot"):
                        if bl_name in table_kv:
                            ext_bl[bl_name] = _yes(bl_name)

                    return {
                        "status": "ok",
                        "mode": "public",
                        "score": score_val,
                        "risk": risk_val or ("low" if score_val < 25 else "medium" if score_val < 50 else "high" if score_val < 75 else "very high"),
                        "is_blacklisted_external": is_bl_ext or any(ext_bl.values()),
                        "proxies": {
                            "vpn": _yes("anonymizing vpn"),
                            "tor": _yes("tor exit node"),
                            "server": _yes("server"),
                            "public_proxy": _yes("public proxy"),
                            "web_proxy": _yes("web proxy"),
                            "robot": _yes("search engine robot"),
                        },
                        "external_blacklists": ext_bl,
                        "org": table_kv.get("organization name", ""),
                        "asn": table_kv.get("asn", ""),
                        "url": pub_url,
                    }
            return {"status": "error", "mode": "public", "message": f"未能解析页面 (HTTP {r.status_code})", "url": pub_url}
    except Exception as exc:
        return {"status": "error", "mode": "public", "message": f"请求超时或失败 ({type(exc).__name__})", "url": pub_url}


async def _fetch_abuseipdb(config: MonitorConfig, ip: str) -> dict[str, Any]:
    api_key = config.abuseipdb_api_key.strip()
    if not api_key:
        return {"status": "no_key", "mode": "api", "message": "未配置 API Key（免费版 1,000 次/天）"}
    try:
        async with create_async_client(
            config,
            channel="proxy",
            timeout=10.0,
            headers={"Key": api_key, "Accept": "application/json"},
        ) as client:
            r = await client.get(f"https://api.abuseipdb.com/api/v2/check?ipAddress={ip}&maxAgeInDays=90")
            if r.status_code == 200:
                d = r.json().get("data") or {}
                return {
                    "status": "ok",
                    "mode": "api",
                    "data": d,
                    "abuseConfidenceScore": int(d.get("abuseConfidenceScore") or 0),
                    "totalReports": int(d.get("totalReports") or 0),
                    "numDistinctUsers": int(d.get("numDistinctUsers") or 0),
                    "usageType": d.get("usageType") or "",
                    "isp": d.get("isp") or "",
                    "domain": d.get("domain") or "",
                    "isWhitelisted": bool(d.get("isWhitelisted")),
                    "isTor": bool(d.get("isTor")),
                    "lastReportedAt": d.get("lastReportedAt") or "",
                }
            if r.status_code in (401, 403):
                return {"status": "auth_error", "mode": "api", "message": f"AbuseIPDB Key 无效 (HTTP {r.status_code})"}
            if r.status_code == 429:
                return {"status": "rate_limited", "mode": "api", "message": "AbuseIPDB 今日额度已用尽 (HTTP 429)"}
            return {"status": "error", "mode": "api", "message": f"HTTP {r.status_code}"}
    except Exception as exc:
        return {"status": "error", "mode": "api", "message": f"请求失败 ({type(exc).__name__})"}


def _extract_ipqs_key(raw: str) -> str:
    """Allow pasting either a raw IPQS API key or the full IPQS endpoint URL."""
    val = raw.strip()
    m = re.search(r"/api/json/ip/([^/?#\s]+)", val, re.I)
    if m:
        return m.group(1).strip()
    return val.strip("/")


async def _fetch_ipqs(config: MonitorConfig, ip: str) -> dict[str, Any]:
    api_key = _extract_ipqs_key(config.ipqs_api_key)
    if not api_key:
        return {"status": "no_key", "mode": "api", "message": "未配置 API Key（免费版 5,000 次/月）"}
    try:
        async with create_async_client(
            config,
            channel="proxy",
            timeout=10.0,
            follow_redirects=True,
            headers={"Accept": "application/json", "User-Agent": "NetPulse/1.0"},
        ) as client:
            r = await client.get(
                f"https://www.ipqualityscore.com/api/json/ip/{api_key}/{ip}?strictness=1&allow_public_access_points=true"
            )
            if r.status_code == 200:
                d = r.json()
                if d.get("success"):
                    return {
                        "status": "ok",
                        "mode": "api",
                        "data": d,
                        "fraud_score": int(d.get("fraud_score") or 0),
                        "proxy": bool(d.get("proxy")),
                        "vpn": bool(d.get("vpn")),
                        "tor": bool(d.get("tor")),
                        "recent_abuse": bool(d.get("recent_abuse")),
                        "bot_status": bool(d.get("bot_status")),
                        "is_crawler": bool(d.get("is_crawler")),
                        "connection_type": d.get("connection_type") or "",
                        "ISP": d.get("ISP") or "",
                        "organization": d.get("organization") or "",
                        "ASN": d.get("ASN"),
                    }
                msg = str(d.get("message") or "请求被拒绝")
                if "key" in msg.lower() or "invalid" in msg.lower() or "unauthorized" in msg.lower():
                    return {"status": "auth_error", "mode": "api", "message": f"IPQS Key 无效: {msg}"}
                if "quota" in msg.lower() or "credit" in msg.lower() or "limit" in msg.lower():
                    return {"status": "rate_limited", "mode": "api", "message": f"IPQS 额度不足: {msg}"}
                return {"status": "error", "mode": "api", "message": msg}
            return {"status": "error", "mode": "api", "message": f"HTTP {r.status_code}"}
    except Exception as exc:
        return {"status": "error", "mode": "api", "message": f"请求失败 ({type(exc).__name__})"}


async def _doh_query(config: MonitorConfig, name: str, rtype: str = "A") -> dict[str, Any] | None:
    """Query Cloudflare DNS-over-HTTPS JSON endpoint through proxy for reliable DNSBL/PTR checks."""
    try:
        async with create_async_client(
            config,
            channel="proxy",
            timeout=6.0,
            headers={"Accept": "application/dns-json"},
        ) as client:
            r = await client.get(f"https://cloudflare-dns.com/dns-query?name={name}&type={rtype}")
            if r.status_code == 200:
                return r.json()
    except Exception:
        pass
    return None


async def _check_dnsbl_lists(config: MonitorConfig, ipv4: str) -> tuple[list[dict[str, Any]], str]:
    """Check reversed IPv4 against major DNSBL zones + resolve PTR record via DoH."""
    reversed_ip = ".".join(reversed(ipv4.split(".")))

    async def _one_zone(item: dict[str, str]) -> dict[str, Any]:
        qname = f"{reversed_ip}.{item['zone']}"
        res = await _doh_query(config, qname, "A")
        if res is None:
            return {**item, "status": "error", "listed": False, "code": None, "note": "查询超时"}
        rcode = res.get("Status")
        answers = res.get("Answer") or []
        if rcode == 3 or not answers:
            # NXDOMAIN -> clean, not listed
            return {**item, "status": "clean", "listed": False, "code": None, "note": "未命中"}
        ips = [str(a.get("data", "")) for a in answers if a.get("type") == 1]
        # Spamhaus returns 127.255.255.252 / .254 / .255 when queried from public resolvers (not a real listing!)
        if any(ip.startswith("127.255.255.") for ip in ips):
            return {
                **item,
                "status": "skipped",
                "listed": False,
                "code": ips[0],
                "note": "公共解析器限流，已跳过",
            }
        # Only 127.x.x.x responses represent valid DNSBL listings
        valid_codes = [ip for ip in ips if ip.startswith("127.")]
        if valid_codes:
            return {
                **item,
                "status": "listed",
                "listed": True,
                "code": valid_codes[0],
                "note": f"命中黑名单 ({valid_codes[0]})",
            }
        return {**item, "status": "clean", "listed": False, "code": None, "note": "未命中"}

    async def _get_ptr() -> str:
        res = await _doh_query(config, f"{reversed_ip}.in-addr.arpa", "PTR")
        if res and res.get("Answer"):
            for ans in res["Answer"]:
                if ans.get("type") == 12 and ans.get("data"):
                    return str(ans["data"]).rstrip(".")
        return ""

    zone_tasks = [_one_zone(z) for z in DNSBL_ZONES]
    results, ptr_record = await asyncio.gather(asyncio.gather(*zone_tasks), _get_ptr())
    return list(results), ptr_record


def _as_dict(val: Any) -> dict[str, Any]:
    return val if isinstance(val, dict) else {}


def _classify_ip_type(
    ipapi: dict[str, Any] | None,
    ip_api: dict[str, Any] | None,
) -> tuple[str, str]:
    ipapi_d = _as_dict(ipapi)
    ip_api_d = _as_dict(ip_api)
    company_type = str(_as_dict(ipapi_d.get("company")).get("type") or "").lower()
    asn_type = str(_as_dict(ipapi_d.get("asn")).get("type") or "").lower()
    is_dc = bool(ipapi_d.get("is_datacenter")) or bool(ip_api_d.get("hosting"))
    is_mobile = bool(ipapi_d.get("is_mobile")) or bool(ip_api_d.get("mobile"))
    is_proxy = bool(ipapi_d.get("is_proxy")) or bool(ip_api_d.get("proxy"))
    is_vpn = bool(ipapi_d.get("is_vpn"))

    if is_mobile and not is_dc:
        return "mobile", IP_TYPE_LABELS["mobile"]
    if company_type == "isp" and asn_type == "isp" and not is_dc:
        return "residential", IP_TYPE_LABELS["residential"]
    if (company_type == "isp" or asn_type == "isp") and not is_dc:
        return "isp", IP_TYPE_LABELS["isp"]
    if company_type == "business" and not is_dc:
        return "business", IP_TYPE_LABELS["business"]
    if company_type == "education":
        return "education", IP_TYPE_LABELS["education"]
    if company_type == "government":
        return "government", IP_TYPE_LABELS["government"]
    if is_dc or company_type == "hosting" or asn_type == "hosting":
        return "hosting", IP_TYPE_LABELS["hosting"]
    if is_proxy or is_vpn:
        return "proxy", IP_TYPE_LABELS["proxy"]
    return "unknown", IP_TYPE_LABELS["unknown"]


def _evaluate_purity(
    ip_type: str,
    flags: dict[str, bool],
    is_native: int,
    abuser_rate: float | None,
    dnsbl_listed: int,
    abuseipdb: dict[str, Any] | None,
    ipqs: dict[str, Any] | None,
    ipquery_risk_score: int | None = None,
    scamalytics: dict[str, Any] | None = None,
) -> tuple[int, int, str, list[dict[str, Any]]]:
    """
    Compute BOTH:
    1) fraud_risk_score (0-100, lower = cleaner; 0 = zero risk, aligned with Scamalytics/IPQS/ipquery/AbuseIPDB).
       Does NOT artificially inflate risk merely for being a clean IDC/ISP ASN.
    2) purity_score (0-100, higher = cleaner, equals 100 - fraud_risk_score for spotless risk alignment).
    IP type (residential/ISP/IDC) & native status are reported transparently alongside without falsifying abuse risk.
    """
    risk_score = 0
    breakdown: list[dict[str, Any]] = []

    # 1. Pure abuse / fraud signals (determine fraud_risk_score)
    if scamalytics and scamalytics.get("status") == "ok" and scamalytics.get("score") is not None:
        sc_score = int(scamalytics["score"])
        sc_risk = scamalytics.get("risk", "")
        sc_mode = "官方 API" if scamalytics.get("mode") == "api" else "公开实时库"
        if sc_score >= 25:
            pen = min(40, int(round(sc_score * 0.45)))
            risk_score += pen
            breakdown.append({
                "label": f"Scamalytics 风险分 {sc_score}/100 ({sc_risk})",
                "delta": -pen,
                "level": "bad" if sc_score >= 60 else "warn",
                "detail": f"来自 Scamalytics {sc_mode}",
            })
        else:
            # Scamalytics 0..24 is 'low' risk (e.g. 0 for clean ISP, 5 for clean AWS)
            if sc_score > 10:
                risk_score += sc_score - 10
            breakdown.append({
                "label": f"Scamalytics 风险分 {sc_score}/100 ({sc_risk or 'low'})",
                "delta": -(sc_score - 10) if sc_score > 10 else 0,
                "level": "good",
                "detail": f"Scamalytics {sc_mode}判定低风险 / 零黑名单",
            })

    if ipquery_risk_score is not None:
        if ipquery_risk_score > 0:
            risk_score += min(40, int(round(ipquery_risk_score * 0.6)))
            breakdown.append({
                "label": f"ipquery.io 风险分 {ipquery_risk_score}/100",
                "delta": -min(40, int(round(ipquery_risk_score * 0.6))),
                "level": "bad" if ipquery_risk_score >= 50 else "warn",
                "detail": "第三方威胁情报库检测到风险信号",
            })
        else:
            breakdown.append({
                "label": "ipquery.io 风险分 0/100（零风控）",
                "delta": 0,
                "level": "good",
                "detail": "权威公开风控库判定无欺诈/滥用风险",
            })

    if flags.get("is_tor"):
        risk_score += 45
        breakdown.append({"label": "Tor 出口节点标记", "delta": -45, "level": "bad", "detail": "极易触发验证码与风控拦截"})
    if flags.get("is_abuser"):
        risk_score += 32
        breakdown.append({"label": "滥用行为记录 (Abuser)", "delta": -32, "level": "bad", "detail": "IP 情报库标记近期存在滥用历史"})
    if flags.get("is_proxy"):
        risk_score += 20
        breakdown.append({"label": "公开代理标记 (Proxy)", "delta": -20, "level": "warn", "detail": "情报库识别存在公开代理特征"})
    if flags.get("is_vpn"):
        risk_score += 15
        breakdown.append({"label": "商用 VPN 标记", "delta": -15, "level": "warn", "detail": "被标记为常见商用 VPN 出口段"})
    if flags.get("is_crawler"):
        risk_score += 8
        breakdown.append({"label": "爬虫特征标记", "delta": -8, "level": "warn", "detail": "曾观测到自动化抓取流量"})

    if not any(flags.get(k) for k in ("is_tor", "is_abuser", "is_proxy", "is_vpn", "is_crawler")):
        breakdown.append({
            "label": "无代理 / VPN / Tor / 滥用标记",
            "delta": 0,
            "level": "good",
            "detail": "所有恶意匿名与滥用标签均为否",
        })

    if abuser_rate is not None and ipquery_risk_score is None:
        if abuser_rate >= 0.05:
            risk_score += 20
            breakdown.append({"label": f"IP 段滥用率偏高 ({abuser_rate:.4f})", "delta": -20, "level": "bad", "detail": "所在 ASN/网段整体滥用比例较高"})
        elif abuser_rate >= 0.01:
            risk_score += 10
            breakdown.append({"label": f"IP 段滥用率中等 ({abuser_rate:.4f})", "delta": -10, "level": "warn", "detail": "所在网段存在一定滥用记录"})
        else:
            breakdown.append({"label": f"IP 段滥用率极低 ({abuser_rate:.4f})", "delta": 0, "level": "good", "detail": "邻居段信誉良好"})

    if dnsbl_listed > 0:
        pen = min(45, dnsbl_listed * 15)
        risk_score += pen
        breakdown.append({"label": f"实时黑名单命中 ({dnsbl_listed} 个 DNSBL)", "delta": -pen, "level": "bad", "detail": "已被主流反垃圾/反滥用黑名单收录"})
    else:
        breakdown.append({"label": "DNSBL 黑名单清白", "delta": 0, "level": "good", "detail": "主流公开实时黑名单零命中"})

    if abuseipdb is not None and abuseipdb.get("status", "ok") == "ok" and abuseipdb.get("abuseConfidenceScore") is not None:
        conf = int(abuseipdb.get("abuseConfidenceScore") or 0)
        if conf > 0:
            pen = min(35, int(round(conf * 0.4)))
            risk_score += pen
            breakdown.append({"label": f"AbuseIPDB 滥用置信度 {conf}%", "delta": -pen, "level": "bad" if conf >= 30 else "warn", "detail": f"近 90 天举报 {abuseipdb.get('totalReports', 0)} 次"})
        else:
            breakdown.append({"label": "AbuseIPDB 0% 举报", "delta": 0, "level": "good", "detail": "近 90 天无滥用举报"})

    if ipqs is not None and ipqs.get("status", "ok") == "ok" and ipqs.get("fraud_score") is not None:
        fraud = int(ipqs.get("fraud_score") or 0)
        if fraud > 25:
            pen = min(35, int(round((fraud - 25) * 0.45)))
            risk_score += pen
            breakdown.append({"label": f"IPQS 欺诈评分 {fraud}/100", "delta": -pen, "level": "bad" if fraud >= 75 else "warn", "detail": "来自 IPQualityScore 商业风险模型"})
        else:
            breakdown.append({"label": f"IPQS 欺诈评分极低 ({fraud}/100)", "delta": 0, "level": "good", "detail": "商业风控数据库低风险"})

    # 2. Informational IP type & native geo attributes (shown transparently without inflating abuse score)
    if ip_type == "residential":
        breakdown.append({"label": "属性：双 ISP 住宅家宽", "delta": 0, "level": "good", "detail": "ASN 与公司类型均为 ISP，拟真度最高"})
    elif ip_type in ("isp", "mobile"):
        breakdown.append({"label": f"属性：{IP_TYPE_LABELS.get(ip_type, ip_type)}", "delta": 0, "level": "good", "detail": "ISP/移动宽带属性，风控友好"})
    elif ip_type == "business":
        breakdown.append({"label": "属性：商业宽带", "delta": 0, "level": "info", "detail": "商业宽带段，风控友好"})
    elif ip_type == "hosting" or flags.get("is_datacenter"):
        breakdown.append({"label": "属性：机房托管 IP (IDC)", "delta": 0, "level": "info", "detail": "数据中心 ASN（Ping0 类站点会对 IDC/ISP 附加基础权重，但不代表存在滥用风控）"})

    if is_native == 1:
        breakdown.append({"label": "归属：原生 IP（多库地理一致）", "delta": 0, "level": "good", "detail": "多源地理定位国家完全一致"})
    elif is_native == 0:
        risk_score += 5
        breakdown.append({"label": "归属：广播 IP / 跨库地理偏移", "delta": -5, "level": "warn", "detail": "ASN 注册国或不同定位库存在差异"})

    fraud_risk_score = max(0, min(100, risk_score))
    purity_score = 100 - fraud_risk_score

    if fraud_risk_score == 0:
        risk_label = "零风控"
    elif fraud_risk_score <= 15:
        risk_label = "极低风险"
    elif fraud_risk_score <= 30:
        risk_label = "低风险"
    elif fraud_risk_score <= 55:
        risk_label = "中等风险"
    else:
        risk_label = "高风险"

    return purity_score, fraud_risk_score, risk_label, breakdown


async def run_ip_quality_check(
    config: MonitorConfig,
    trigger: str = "manual",
    target_ip: str | None = None,
) -> dict[str, Any]:
    """Run full multi-source IP quality, Scamalytics/AbuseIPDB/IPQS/IPinfo, geolocation consensus, and DNSBL audit."""
    ts = utc_now_iso()
    custom_target = target_ip.strip() if target_ip and _is_valid_ipv4(target_ip.strip()) else None

    if custom_target:
        quick = {"proxy_ipv4": custom_target, "cf_colo": None, "cf_loc": None, "warp": None}
        proxy_ipv6 = None
        direct_info = {"ip": None, "country": None, "country_code": None, "city": None, "isp": None, "asn": None}
    else:
        # Step 1: Discover proxy IPv4, proxy IPv6, and direct local IPv4 concurrently
        quick, proxy_ipv6, direct_info = await asyncio.gather(
            quick_exit_ip_check(config),
            _get_proxy_ipv6(config),
            _get_direct_ip_info(config),
        )

    proxy_ipv4 = quick.get("proxy_ipv4")
    if not proxy_ipv4:
        return {
            "ts": ts,
            "trigger": trigger,
            "error": "无法获取代理出口 IPv4，请检查代理配置或网络连接",
            "proxy_ipv4": None,
            "proxy_ipv6": proxy_ipv6,
            "direct_ipv4": direct_info.get("ip"),
            "direct_info": direct_info,
            "purity_score": None,
            "fraud_risk_score": None,
            "risk_level": "不可达",
            "dnsbl": [],
            "dnsbl_listed": 0,
            "dnsbl_checked": 0,
            "authoritative": {},
            "sources": {},
            "score_breakdown": [],
        }

    # Step 2: Query ALL authoritative + free IP intelligence sources + DNSBL + PTR concurrently
    ipapi_res, ipquery_res, ip_api_res, ipwhois_res, ipinfo_env, scam_env, abuse_env, ipqs_env, dnsbl_tuple = await asyncio.gather(
        _fetch_ipapi_is(config, proxy_ipv4),
        _fetch_ipquery(config, proxy_ipv4),
        _fetch_ip_api_com(config, proxy_ipv4),
        _fetch_ipwhois(config, proxy_ipv4),
        _fetch_ipinfo(config, proxy_ipv4),
        _fetch_scamalytics(config, proxy_ipv4),
        _fetch_abuseipdb(config, proxy_ipv4),
        _fetch_ipqs(config, proxy_ipv4),
        _check_dnsbl_lists(config, proxy_ipv4),
    )
    dnsbl_items, doh_ptr = dnsbl_tuple
    ipinfo_res = ipinfo_env.get("data") if ipinfo_env.get("status") == "ok" else None
    abuse_ok = abuse_env if abuse_env.get("status") == "ok" else None
    ipqs_ok = ipqs_env if ipqs_env.get("status") == "ok" else None
    scam_ok = scam_env if scam_env.get("status") == "ok" else None

    # Step 3: Normalize & cross-validate geolocation / ASN / org / PTR
    ipapi_d = _as_dict(ipapi_res)
    ipquery_d = _as_dict(ipquery_res)
    ip_api_d = _as_dict(ip_api_res)
    ipwhois_d = _as_dict(ipwhois_res)
    ipinfo_d = _as_dict(ipinfo_res)

    loc_is = _as_dict(ipapi_d.get("location"))
    asn_is = _as_dict(ipapi_d.get("asn"))
    comp_is = _as_dict(ipapi_d.get("company"))
    loc_q = _as_dict(ipquery_d.get("location"))
    isp_q = _as_dict(ipquery_d.get("isp"))
    risk_q = _as_dict(ipquery_d.get("risk"))
    conn_who = _as_dict(ipwhois_d.get("connection"))
    tz_who = _as_dict(ipwhois_d.get("timezone"))

    country_code = str(
        loc_is.get("country_code")
        or loc_q.get("country_code")
        or ip_api_d.get("countryCode")
        or ipwhois_d.get("country_code")
        or ipinfo_d.get("country")
        or quick.get("cf_loc")
        or ""
    ).upper()
    country = (
        loc_is.get("country")
        or loc_q.get("country")
        or ip_api_d.get("country")
        or ipwhois_d.get("country")
        or country_code
    )
    city = (
        loc_is.get("city")
        or loc_q.get("city")
        or ip_api_d.get("city")
        or ipwhois_d.get("city")
        or ipinfo_d.get("city")
        or ""
    )
    region = loc_is.get("state") or loc_q.get("state") or ip_api_d.get("regionName") or ipwhois_d.get("region") or ""
    timezone_str = (
        loc_is.get("timezone")
        or loc_q.get("timezone")
        or ip_api_d.get("timezone")
        or tz_who.get("id")
        or ipinfo_d.get("timezone")
        or ""
    )

    raw_asn_field = ipapi_d.get("asn") if isinstance(ipapi_d.get("asn"), str) else ""
    asn_num = asn_is.get("asn") or conn_who.get("asn") or _as_dict(scam_ok).get("asn") or raw_asn_field
    asn_str = f"AS{asn_num}" if asn_num and not str(asn_num).upper().startswith("AS") else (
        str(asn_num) if asn_num else (isp_q.get("asn") or str(ip_api_d.get("as") or "").split(" ")[0])
    )
    org = (
        asn_is.get("org")
        or comp_is.get("name")
        or isp_q.get("org")
        or ip_api_d.get("org")
        or conn_who.get("org")
        or _as_dict(scam_ok).get("org")
        or ""
    )
    isp = comp_is.get("name") or isp_q.get("isp") or ip_api_d.get("isp") or conn_who.get("isp") or org
    ptr_record = ip_api_d.get("reverse") or ipinfo_d.get("hostname") or doh_ptr or ""

    # Cross-source country consensus & native/broadcast determination
    country_votes: dict[str, str] = {}
    if loc_is.get("country_code"):
        country_votes["ipapi.is"] = str(loc_is["country_code"]).upper()
    if loc_q.get("country_code"):
        country_votes["ipquery.io"] = str(loc_q["country_code"]).upper()
    if (ip_api_res or {}).get("countryCode"):
        country_votes["ip-api.com"] = str(ip_api_res["countryCode"]).upper()
    if (ipwhois_res or {}).get("country_code"):
        country_votes["ipwho.is"] = str(ipwhois_res["country_code"]).upper()
    if (ipinfo_res or {}).get("country"):
        country_votes["ipinfo.io"] = str(ipinfo_res["country"]).upper()
    if quick.get("cf_loc"):
        country_votes["Cloudflare"] = str(quick["cf_loc"]).upper()

    asn_country = str(asn_is.get("country") or "").upper()
    unique_geo_countries = set(country_votes.values())
    if asn_country and country_code:
        is_native = 1 if (asn_country == country_code and len(unique_geo_countries) == 1) else 0
    elif len(unique_geo_countries) == 1:
        is_native = 1
    elif len(unique_geo_countries) > 1:
        is_native = 0
    else:
        is_native = -1

    # Enrich classification & flags with ipquery.io + Scamalytics + AbuseIPDB when ipapi.is lacks type metadata
    sc_proxies = _as_dict(_as_dict(scam_ok).get("proxies"))
    abuse_usage = str(_as_dict(abuse_ok).get("usageType") or "").lower()
    ip_type, ip_type_label = _classify_ip_type(ipapi_res, ip_api_res)
    if ip_type == "unknown":
        fallback_is_dc = bool(risk_q.get("is_datacenter")) or bool(sc_proxies.get("server")) or ("data center" in abuse_usage or "hosting" in abuse_usage)
        fallback_is_isp = ("isp" in abuse_usage) or (bool(scam_ok) and not fallback_is_dc) or (bool(risk_q) and not fallback_is_dc)
        fallback_meta = {
            "is_datacenter": fallback_is_dc,
            "is_mobile": bool(risk_q.get("is_mobile")) or ("mobile" in abuse_usage),
            "is_proxy": bool(risk_q.get("is_proxy")) or bool(sc_proxies.get("public_proxy")) or bool(sc_proxies.get("web_proxy")),
            "is_vpn": bool(risk_q.get("is_vpn")) or bool(sc_proxies.get("vpn")),
            "company": {"type": "hosting" if fallback_is_dc else ("isp" if fallback_is_isp else "")},
            "asn": {"type": "hosting" if fallback_is_dc else ("isp" if "fixed line isp" in abuse_usage else "")},
        }
        ip_type, ip_type_label = _classify_ip_type(fallback_meta, ip_api_res)

    ipinfo_priv = (ipinfo_env.get("privacy") or {}) if ipinfo_env.get("status") == "ok" else {}
    flags = {
        "is_datacenter": bool((ipapi_res or {}).get("is_datacenter")) or bool(risk_q.get("is_datacenter")) or bool((ip_api_res or {}).get("hosting")) or bool(sc_proxies.get("server")) or bool(ipinfo_priv.get("hosting")),
        "is_proxy": bool((ipapi_res or {}).get("is_proxy")) or bool(risk_q.get("is_proxy")) or bool((ip_api_res or {}).get("proxy")) or bool(sc_proxies.get("public_proxy")) or bool(sc_proxies.get("web_proxy")) or bool((ipqs_ok or {}).get("proxy")) or bool(ipinfo_priv.get("proxy")),
        "is_vpn": bool((ipapi_res or {}).get("is_vpn")) or bool(risk_q.get("is_vpn")) or bool(sc_proxies.get("vpn")) or bool((ipqs_ok or {}).get("vpn")) or bool(ipinfo_priv.get("vpn")),
        "is_tor": bool((ipapi_res or {}).get("is_tor")) or bool(risk_q.get("is_tor")) or bool(sc_proxies.get("tor")) or bool((ipqs_ok or {}).get("tor")) or bool((abuse_ok or {}).get("isTor")) or bool(ipinfo_priv.get("tor")),
        "is_abuser": bool((ipapi_res or {}).get("is_abuser")) or bool((ipqs_ok or {}).get("recent_abuse")),
        "is_crawler": bool((ipapi_res or {}).get("is_crawler")) or bool((ipqs_ok or {}).get("is_crawler")) or bool(sc_proxies.get("robot")),
        "is_mobile": bool((ipapi_res or {}).get("is_mobile")) or bool(risk_q.get("is_mobile")) or bool((ip_api_res or {}).get("mobile")),
        "is_satellite": bool((ipapi_res or {}).get("is_satellite")),
    }

    abuser_rate = _parse_abuser_score(comp_is.get("abuser_score"))
    if abuser_rate is None:
        abuser_rate = _parse_abuser_score(asn_is.get("abuser_score"))
    if abuser_rate is None and risk_q.get("risk_score") is not None:
        abuser_rate = round(float(risk_q["risk_score"]) / 1000.0, 4)

    dnsbl_checked = sum(1 for item in dnsbl_items if item["status"] in ("clean", "listed"))
    dnsbl_listed = sum(1 for item in dnsbl_items if item["listed"])

    ipquery_risk = int(risk_q["risk_score"]) if risk_q.get("risk_score") is not None else None
    purity_score, fraud_risk_score, risk_level, score_breakdown = _evaluate_purity(
        ip_type=ip_type,
        flags=flags,
        is_native=is_native,
        abuser_rate=abuser_rate,
        dnsbl_listed=dnsbl_listed,
        abuseipdb=abuse_ok,
        ipqs=ipqs_ok,
        ipquery_risk_score=ipquery_risk,
        scamalytics=scam_ok,
    )

    same_as_direct = bool(direct_info.get("ip") and direct_info["ip"] == proxy_ipv4)

    return {
        "ts": ts,
        "trigger": trigger,
        "custom_target": bool(custom_target),
        "proxy_ipv4": proxy_ipv4,
        "proxy_ipv6": proxy_ipv6,
        "direct_ipv4": direct_info.get("ip"),
        "direct_info": direct_info,
        "same_as_direct": same_as_direct,
        "cf_colo": quick.get("cf_colo"),
        "country_code": country_code,
        "country": country,
        "region": region,
        "city": city,
        "timezone": timezone_str,
        "asn": asn_str,
        "asn_country": asn_country,
        "asn_type": asn_is.get("type") or "",
        "company_type": comp_is.get("type") or "",
        "asn_route": asn_is.get("route") or "",
        "org": org,
        "isp": isp,
        "ptr": ptr_record,
        "ip_type": ip_type,
        "ip_type_label": ip_type_label,
        "is_native": is_native,
        "native_label": "原生 IP" if is_native == 1 else ("广播 / 偏移 IP" if is_native == 0 else "未知"),
        "country_votes": country_votes,
        "flags": flags,
        "abuser_score_raw": (
            comp_is.get("abuser_score")
            or asn_is.get("abuser_score")
            or (f"ipquery 风险分 {ipquery_risk}/100" if ipquery_risk is not None else "")
        ),
        "abuser_rate": abuser_rate,
        "ipquery_risk_score": ipquery_risk,
        "fraud_risk_score": fraud_risk_score,
        "purity_score": purity_score,
        "risk_level": risk_level,
        "score_breakdown": score_breakdown,
        "dnsbl": dnsbl_items,
        "dnsbl_listed": dnsbl_listed,
        "dnsbl_checked": dnsbl_checked,
        "authoritative": {
            "scamalytics": scam_env,
            "abuseipdb": abuse_env,
            "ipqs": ipqs_env,
            "ipinfo": ipinfo_env,
        },
        "third_party": {
            "scamalytics": scam_ok,
            "abuseipdb": abuse_ok,
            "ipqs": ipqs_ok,
            "ipinfo_has_token": bool(config.ipinfo_token.strip()),
        },
        "sources_ok": {
            "Scamalytics": scam_ok is not None,
            "AbuseIPDB": abuse_ok is not None,
            "IPQS": ipqs_ok is not None,
            "IPinfo": ipinfo_res is not None,
            "ipquery.io": ipquery_res is not None,
            "ip-api.com": ip_api_res is not None,
            "ipwho.is": ipwhois_res is not None,
            "ipapi.is": ipapi_res is not None,
        },
    }
