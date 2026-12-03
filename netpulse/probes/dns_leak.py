"""Real multi-layer DNS leak detector (ipleak.net standard proxy domain + bash.ws unlisted domain + OS DNS)."""

from __future__ import annotations

import asyncio
import secrets
import socket
from typing import Any

import dns.resolver

from ..config import MonitorConfig
from ..db import utc_now_iso
from ..http_client import create_async_client
from .ip_quality import _get_direct_ip_info, quick_exit_ip_check

DOMESTIC_KEYWORDS = (
    "china",
    "chinanet",
    "chinatelecom",
    "china unicom",
    "china mobile",
    "cmnet",
    "cncgroup",
    "alibaba",
    "aliyun",
    "tencent",
    "dnspod",
    "114dns",
    "baidu",
    "cernet",
    "中国",
)


def _geo_is_domestic(geo_str: str | None, direct_country: str | None) -> bool:
    if not geo_str:
        return False
    low = geo_str.lower()
    if any(k in low for k in DOMESTIC_KEYWORDS):
        if "hong kong" in low or "taiwan" in low or "macao" in low:
            return False
        return True
    if direct_country and direct_country.lower() in low and direct_country.upper() == "CN":
        return True
    return False


def _get_os_configured_dns() -> list[str]:
    try:
        resolver = dns.resolver.Resolver()
        return [str(ns) for ns in resolver.nameservers]
    except Exception:
        return []


def _local_dns_whoami_sync() -> dict[str, Any]:
    """Query Akamai whoami and Google o-o.myaddr via OS default DNS resolver."""
    out: dict[str, Any] = {"akamai_resolver_ip": None, "google_resolver_ip": None}
    try:
        resolver = dns.resolver.Resolver()
        resolver.lifetime = 3.5
        try:
            ans = resolver.resolve("whoami.akamai.net", "A")
            for rdata in ans:
                out["akamai_resolver_ip"] = rdata.to_text()
                break
        except Exception:
            pass
        try:
            ans = resolver.resolve("o-o.myaddr.l.google.com", "TXT")
            for rdata in ans:
                txt = rdata.to_text().strip('"')
                if "." in txt or ":" in txt:
                    out["google_resolver_ip"] = txt
                    break
        except Exception:
            pass
    except Exception:
        pass
    return out


async def _enrich_resolver_ips(config: MonitorConfig, ips: list[str]) -> dict[str, dict[str, str]]:
    """Batch-enrich DNS resolver IPs with country & ISP via ip-api.com batch endpoint."""
    unique_ips = list(dict.fromkeys(ip for ip in ips if ip))
    if not unique_ips:
        return {}
    mapping: dict[str, dict[str, str]] = {}
    try:
        async with create_async_client(config, channel="proxy", timeout=8.0) as client:
            r = await client.post(
                "http://ip-api.com/batch?fields=status,country,countryCode,isp,org,as,query",
                json=unique_ips[:50],
            )
            if r.status_code == 200 and isinstance(r.json(), list):
                for row in r.json():
                    if row.get("status") == "success" and row.get("query"):
                        q = str(row["query"])
                        cc = str(row.get("countryCode") or "").upper()
                        country = str(row.get("country") or "")
                        isp = str(row.get("isp") or row.get("org") or "")
                        asn = str(row.get("as") or "").split(" ")[0]
                        mapping[q] = {
                            "country_code": cc,
                            "geo": f"{country} - {asn} {isp}".strip(" -"),
                        }
    except Exception:
        pass
    return mapping


async def _query_ipleak_proxy_dns(config: MonitorConfig) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """
    Query ipleak.net's real DNS leak detection API through the configured proxy.
    Tests how standard proxy-matched domains resolve DNS (matching ipleak.net in browser).
    """
    seen: dict[str, int] = {}
    ipleak_exit: dict[str, Any] = {}

    async def _one_dns() -> dict[str, int]:
        token = secrets.token_hex(20)
        try:
            async with create_async_client(config, channel="proxy", timeout=8.0) as client:
                r = await client.get(f"https://{token}.ipleak.net/dnsdetection/")
                if r.status_code == 200:
                    data = r.json()
                    ip_map = data.get("ip")
                    if isinstance(ip_map, dict):
                        return {str(k): int(v) for k, v in ip_map.items()}
        except Exception:
            pass
        return {}

    async def _get_exit() -> dict[str, Any]:
        try:
            async with create_async_client(config, channel="proxy", timeout=7.5) as client:
                r = await client.get("https://ipleak.net/json/")
                if r.status_code == 200:
                    d = r.json()
                    if isinstance(d, dict) and d.get("ip"):
                        return {
                            "ip": d.get("ip"),
                            "country_code": str(d.get("country_code") or "").upper(),
                            "country": d.get("country_name") or "",
                            "isp": d.get("isp_name") or "",
                            "asn": f"AS{d['as_number']}" if d.get("as_number") else "",
                        }
        except Exception:
            pass
        return {}

    r1, r2, r3, exit_res = await asyncio.gather(_one_dns(), _one_dns(), _one_dns(), _get_exit())
    ipleak_exit = exit_res
    for d in (r1, r2, r3):
        for ip, hits in d.items():
            seen[ip] = seen.get(ip, 0) + hits

    if not seen:
        return [], ipleak_exit

    geo_map = await _enrich_resolver_ips(config, list(seen.keys()))
    resolvers = []
    for ip, hits in seen.items():
        g = geo_map.get(ip, {})
        resolvers.append(
            {
                "ip": ip,
                "geo": g.get("geo") or "",
                "country_code": g.get("country_code") or "",
                "edns_ip": None,
                "edns_geo": None,
                "hits": hits,
                "source": "ipleak.net (标准代理域)",
                "probe_type": "standard",
            }
        )
    return resolvers, ipleak_exit


def _parse_bash_ws_rows(rows: Any, source_label: str, probe_type: str) -> list[dict[str, Any]]:
    if not isinstance(rows, list):
        return []
    seen: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        if row.get("type") != "dns" or not row.get("ip"):
            continue
        ip = str(row["ip"]).strip()
        country = row.get("country_name") or row.get("country") or ""
        asn = row.get("asn") or row.get("org") or ""
        geo = f"{country} - {asn}".strip(" -")
        if ip not in seen:
            seen[ip] = {
                "ip": ip,
                "geo": geo,
                "country_code": str(row.get("country") or "").upper(),
                "edns_ip": None,
                "edns_geo": None,
                "hits": 1,
                "source": source_label,
                "probe_type": probe_type,
            }
        else:
            seen[ip]["hits"] += 1
    return list(seen.values())


async def _query_bash_ws_proxy_dns(config: MonitorConfig) -> list[dict[str, Any]]:
    """
    Query bash.ws through the proxy to detect whether unlisted/obscure domains trigger
    local domestic GEOIP DNS pre-resolution in rule-based proxy modes.
    """
    test_id = str(secrets.randbelow(8999999) + 1000000)
    try:
        async with create_async_client(config, channel="proxy", timeout=6.5, follow_redirects=False) as client:
            await asyncio.gather(
                *[client.get(f"https://{i}.{test_id}.bash.ws") for i in range(1, 5)],
                return_exceptions=True,
            )
            await asyncio.sleep(0.45)
            r = await client.get(f"https://bash.ws/dnsleak/test/{test_id}?json")
            if r.status_code == 200:
                return _parse_bash_ws_rows(r.json(), "bash.ws (冷门未收录域)", "unlisted")
    except Exception:
        pass
    return []


async def _query_bash_ws_system_dns(config: MonitorConfig) -> list[dict[str, Any]]:
    """Trigger pure OS DNS lookups against bash.ws to observe local Windows system DNS."""
    test_id = str(secrets.randbelow(8999999) + 1000000)

    def _trigger_os_lookups() -> None:
        for i in range(1, 5):
            host = f"{i}.{test_id}.bash.ws"
            try:
                socket.getaddrinfo(host, 80)
            except Exception:
                pass

    try:
        await asyncio.wait_for(asyncio.to_thread(_trigger_os_lookups), timeout=6.0)
    except Exception:
        return []

    await asyncio.sleep(0.45)
    try:
        async with create_async_client(config, channel="proxy", timeout=8.0) as client:
            r = await client.get(f"https://bash.ws/dnsleak/test/{test_id}?json")
            if r.status_code == 200:
                return _parse_bash_ws_rows(r.json(), "bash.ws (系统 DNS)", "system")
    except Exception:
        pass
    return []


def _mark_domestic(resolvers: list[dict[str, Any]], direct_country: str) -> list[dict[str, Any]]:
    leaks = []
    for r in resolvers:
        r_cc = str(r.get("country_code") or "").upper()
        is_dom = (r_cc == "CN") or _geo_is_domestic(r.get("geo"), direct_country)
        r["is_domestic"] = is_dom
        r["ecs_leaked"] = False
        if is_dom:
            leaks.append(r)
    return leaks


async def run_dns_leak_test(config: MonitorConfig, trigger: str = "manual") -> dict[str, Any]:
    """
    Run multi-layer DNS leak detection distinguishing:
    1) Standard proxy-routed domain DNS (ipleak.net)
    2) Unlisted domain DNS (bash.ws — catches rule-mode GEOIP local pre-resolution)
    3) Local OS system DNS (non-proxied)
    """
    ts = utc_now_iso()
    os_configured_dns = _get_os_configured_dns()

    quick_proxy, direct_info, ipleak_tuple, bash_proxy, sys_bash, whoami = await asyncio.gather(
        quick_exit_ip_check(config),
        _get_direct_ip_info(config),
        _query_ipleak_proxy_dns(config),
        _query_bash_ws_proxy_dns(config),
        _query_bash_ws_system_dns(config),
        asyncio.to_thread(_local_dns_whoami_sync),
    )
    ipleak_resolvers, ipleak_exit = ipleak_tuple

    proxy_ip = quick_proxy.get("proxy_ipv4") or ipleak_exit.get("ip")
    proxy_country = (quick_proxy.get("cf_loc") or ipleak_exit.get("country_code") or "").upper()
    direct_ip = direct_info.get("ip")
    direct_country = (direct_info.get("country_code") or "").upper()
    proxy_overseas = bool(proxy_country and proxy_country != "CN")

    ipleak_leaks = _mark_domestic(ipleak_resolvers, direct_country) if proxy_overseas else []
    bash_leaks = _mark_domestic(bash_proxy, direct_country) if proxy_overseas else []
    sys_domestic = _mark_domestic(sys_bash, direct_country)

    # Combined proxy resolver list (ipleak.net first, then bash.ws)
    proxy_resolvers = ipleak_resolvers + bash_proxy
    system_resolvers = sys_bash

    # Check if different domains exit from different proxy IPs (multi-exit split routing)
    multi_exit_note = ""
    if proxy_ip and ipleak_exit.get("ip") and proxy_ip != ipleak_exit["ip"]:
        multi_exit_note = (
            f"检测到多出口分流：ipleak.net 出口为 {ipleak_exit['ip']} ({ipleak_exit.get('isp', '')})，"
            f"常规/Cloudflare 出口为 {proxy_ip}"
        )

    # Intelligent 4-tier verdict
    leaked = False
    verdict = "safe"
    summary = ""
    recommendations: list[str] = []

    if not ipleak_resolvers and not bash_proxy:
        verdict = "error"
        summary = "未能获取代理通道的 DNS 解析结果，请检查代理连通性"
        recommendations.append("确认本地代理端口正常运行且可访问外部 HTTPS 服务")
    elif ipleak_leaks:
        # Even standard proxy domain (ipleak.net) resolved through domestic DNS -> TRUE LEAK
        leaked = True
        verdict = "leak"
        summary = f"检测到真实 DNS 泄露：标准代理域（ipleak.net）也落入了国内 DNS（{ipleak_leaks[0]['ip']} · {ipleak_leaks[0]['geo']}）！"
        recommendations.append("请在代理客户端开启「远程 DNS 解析 / Fake-IP」，避免代理域名由本地国内 DNS 解析")
        recommendations.append("检查当前所选代理端口（例如 7900 与 7897 规则可能不同），确认监听端口启用了纯净海外 DoH/DoT 上游")
    elif ipleak_resolvers and not ipleak_leaks and bash_leaks:
        # ipleak.net is 100% clean overseas DNS, while obscure bash.ws triggered local GEOIP pre-lookup!
        leaked = False
        verdict = "rule_geoip_leak"
        summary = (
            f"标准代理域（ipleak.net）零泄露，全程走海外 DNS（{ipleak_resolvers[0]['ip']}）；"
            f"仅冷门未收录域（bash.ws）在规则模式下触发了本地国内 DNS 预解析（用于判断 GEOIP,CN）"
        )
        recommendations.append("日常访问主流海外网站（命中代理规则的域名）与 ipleak.net 均无 DNS 泄露")
        recommendations.append("冷门新域名之所以出现国内 DNS，是因为代理规则模式需本地解析 IP 以匹配 GEOIP,CN；如希望连冷门域名也零预解析，可在代理客户端启用 Fake-IP 或将 fallback 设为纯海外 DoH")
    elif not ipleak_resolvers and bash_leaks:
        leaked = True
        verdict = "leak"
        summary = f"代理通道检测到国内 DNS 解析（{bash_leaks[0]['ip']} · {bash_leaks[0]['geo']}）"
        recommendations.append("建议在代理内核开启 Fake-IP 或禁用国内 DNS 并发抢答海外域名")
    elif config.proxy_mode == "direct" and proxy_overseas and sys_domestic:
        leaked = True
        verdict = "leak"
        summary = f"TUN / 系统全局模式下检测到本机 DNS 泄露（{sys_domestic[0]['ip']} · {sys_domestic[0]['geo']}）！"
        recommendations.append("检查 TUN 模式下的 dns-hijack / auto-route 是否已开启")
    elif sys_domestic and proxy_overseas:
        leaked = False
        verdict = "proxy_safe_local_direct"
        summary = "代理通道 DNS 全程零泄露（含标准域与冷门域）；仅未走代理的本机系统程序使用本地运营商 DNS（端口代理模式下属正常）"
        recommendations.append("代理流量 DNS 隔离状态优秀，建议同时运行右侧 WebRTC 检测验证浏览器 UDP 通道")
    else:
        leaked = False
        verdict = "safe"
        summary = "全链路 DNS 零泄露！标准代理域、冷门域与本机解析均未见国内运营商 DNS"
        recommendations.append("当前 DNS 隐私防护极佳，建议同时运行右侧浏览器 WebRTC 检测")

    if multi_exit_note:
        recommendations.insert(0, multi_exit_note)

    return {
        "ts": ts,
        "trigger": trigger,
        "verdict": verdict,
        "leaked": leaked,
        "summary": summary,
        "recommendations": recommendations,
        "multi_exit_note": multi_exit_note,
        "ipleak_exit": ipleak_exit,
        "proxy_mode": config.proxy_mode,
        "proxy_ip": proxy_ip,
        "proxy_country": proxy_country,
        "direct_ip": direct_ip,
        "direct_country": direct_country,
        "direct_isp": direct_info.get("isp"),
        "os_configured_dns": os_configured_dns,
        "whoami": whoami,
        "ipleak_resolvers": ipleak_resolvers,
        "bash_proxy_resolvers": bash_proxy,
        "proxy_resolvers": proxy_resolvers,
        "system_resolvers": system_resolvers,
        "proxy_dns_count": len(ipleak_resolvers) if ipleak_resolvers else len(proxy_resolvers),
        "system_dns_count": len(system_resolvers),
        "ipleak_leak_count": len(ipleak_leaks),
        "bash_leak_count": len(bash_leaks),
        "proxy_leak_count": len(ipleak_leaks),
        "ecs_leak_count": 0,
    }
