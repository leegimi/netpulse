"""Configuration schema, proxy auto-detection, and defaults for NetPulse."""

from __future__ import annotations

import asyncio
import os
import sys
from typing import Any
from urllib.parse import urlparse

from pydantic import BaseModel, Field


class LatencyTarget(BaseModel):
    id: str
    name: str
    url: str
    channel: str = "proxy"  # "proxy" or "direct"
    enabled: bool = True


DEFAULT_LATENCY_TARGETS: list[dict[str, Any]] = [
    {
        "id": "cloudflare",
        "name": "Cloudflare Edge",
        "url": "https://cp.cloudflare.com/generate_204",
        "channel": "proxy",
        "enabled": True,
    },
    {
        "id": "google",
        "name": "Google 204",
        "url": "https://www.gstatic.com/generate_204",
        "channel": "proxy",
        "enabled": True,
    },
    {
        "id": "github",
        "name": "GitHub",
        "url": "https://github.com/robots.txt",
        "channel": "proxy",
        "enabled": True,
    },
    {
        "id": "youtube",
        "name": "YouTube",
        "url": "https://www.youtube.com/generate_204",
        "channel": "proxy",
        "enabled": True,
    },
    {
        "id": "openai",
        "name": "OpenAI / ChatGPT",
        "url": "https://chatgpt.com/cdn-cgi/trace",
        "channel": "proxy",
        "enabled": True,
    },
    {
        "id": "direct_cn",
        "name": "国内直连基准",
        "url": "https://connect.rom.miui.com/generate_204",
        "channel": "direct",
        "enabled": True,
    },
]

COMMON_PROXY_PORTS: list[tuple[int, str]] = [
    (7897, "Clash Verge / Mihomo 默认端口"),
    (7890, "Clash 混合端口"),
    (7900, "本地代理端口 (7900)"),
    (7891, "Clash SOCKS 端口"),
    (10808, "v2rayN SOCKS5 端口"),
    (10809, "v2rayN HTTP 端口"),
    (1080, "通用 SOCKS5 端口"),
    (2080, "Sing-box / Nekoray 端口"),
    (2081, "Nekoray HTTP 端口"),
    (7898, "Mihomo 备用端口"),
    (8888, "本地 HTTP 代理"),
    (10801, "Shadowrocket / 通用代理"),
]


def normalize_proxy_url(raw: str | None) -> str:
    """Normalize user-entered proxy URLs for httpx/socksio."""
    if not raw:
        return ""
    val = raw.strip()
    if not val:
        return ""
    # Handle Windows registry format like "http=127.0.0.1:7897;https=127.0.0.1:7897"
    if ";" in val and "=" in val:
        parts = {}
        for item in val.split(";"):
            if "=" in item:
                k, v = item.split("=", 1)
                parts[k.strip().lower()] = v.strip()
        val = parts.get("https") or parts.get("http") or parts.get("socks") or next(iter(parts.values()), "")
    if "://" not in val:
        val = f"http://{val}"
    # httpx/httpcore socksio expects socks5:// (which uses rdns=True by default)
    if val.lower().startswith("socks5h://"):
        val = "socks5://" + val[len("socks5h://") :]
    elif val.lower().startswith("socks4a://"):
        val = "socks4://" + val[len("socks4a://") :]
    parsed = urlparse(val)
    if not parsed.hostname:
        return ""
    return val


def detect_windows_system_proxy() -> dict[str, Any]:
    """Read Windows Internet Settings registry & environment proxy variables."""
    result: dict[str, Any] = {
        "enabled": False,
        "proxy_url": "",
        "raw": "",
        "source": "none",
    }

    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
            ) as key:
                enabled_val, _ = winreg.QueryValueEx(key, "ProxyEnable")
                server_val = ""
                try:
                    server_val, _ = winreg.QueryValueEx(key, "ProxyServer")
                except FileNotFoundError:
                    server_val = ""
                if enabled_val and server_val:
                    norm = normalize_proxy_url(str(server_val))
                    if norm:
                        return {
                            "enabled": True,
                            "proxy_url": norm,
                            "raw": str(server_val),
                            "source": "windows_registry",
                        }
        except Exception:
            pass

    for env_key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        env_val = os.environ.get(env_key)
        if env_val:
            norm = normalize_proxy_url(env_val)
            if norm:
                return {
                    "enabled": True,
                    "proxy_url": norm,
                    "raw": env_val,
                    "source": f"env:{env_key}",
                }

    return result


async def _probe_single_port(port: int, hint: str) -> dict[str, Any] | None:
    """Fast local TCP check + protocol sniff (HTTP vs SOCKS5) on 127.0.0.1."""
    host = "127.0.0.1"
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=0.35)
    except Exception:
        return None

    protocol = "http"
    try:
        # Try SOCKS5 greeting: version 5, 1 method, no-auth (0x00)
        writer.write(b"\x05\x01\x00")
        await writer.drain()
        data = await asyncio.wait_for(reader.read(2), timeout=0.25)
        if len(data) == 2 and data[0] == 5:
            protocol = "socks5"
    except Exception:
        protocol = "http"
    finally:
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:
            pass

    # If port is known mixed port (Clash/Mihomo 7890/7897), HTTP is usually easiest & supports all probes cleanly
    if port in (7890, 7897, 7898, 2080):
        # Check if HTTP also responds
        try:
            r2, w2 = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=0.3)
            w2.write(b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
            await w2.drain()
            resp = await asyncio.wait_for(r2.read(16), timeout=0.25)
            w2.close()
            await w2.wait_closed()
            if resp.startswith(b"HTTP/"):
                protocol = "http"
        except Exception:
            pass

    return {
        "host": host,
        "port": port,
        "protocol": protocol,
        "url": f"{protocol}://{host}:{port}",
        "hint": hint,
    }


async def detect_local_proxies() -> dict[str, Any]:
    """Detect system proxy settings and scan common local proxy ports."""
    sys_proxy = detect_windows_system_proxy()
    tasks = [_probe_single_port(port, hint) for port, hint in COMMON_PROXY_PORTS]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    discovered = [r for r in results if isinstance(r, dict)]

    # Mark matching system proxy
    for item in discovered:
        item["is_system_proxy"] = bool(
            sys_proxy["enabled"] and sys_proxy["proxy_url"].endswith(f":{item['port']}")
        )

    recommended = ""
    if sys_proxy["enabled"] and sys_proxy["proxy_url"]:
        recommended = sys_proxy["proxy_url"]
    elif discovered:
        recommended = discovered[0]["url"]

    return {
        "system_proxy": sys_proxy,
        "discovered": discovered,
        "recommended_url": recommended,
    }


class MonitorConfig(BaseModel):
    node_name: str = "我的主力节点"
    proxy_mode: str = "custom"  # "custom" | "system" | "direct"
    proxy_url: str = ""
    auto_monitor_enabled: bool = True
    background_network_probes_enabled: bool = False
    latency_interval_sec: int = Field(default=60, ge=15, le=3600)
    ip_check_interval_sec: int = Field(default=300, ge=60, le=86400)
    dns_check_interval_sec: int = Field(default=900, ge=120, le=86400)
    gpt_degrade_interval_sec: int = Field(default=600, ge=120, le=86400)
    agy_degrade_interval_sec: int = Field(default=600, ge=120, le=86400)
    auto_speedtest_enabled: bool = False
    speedtest_interval_min: int = Field(default=360, ge=30, le=10080)
    speedtest_preset: str = "standard"  # "light" | "standard" | "full"
    scheduled_speedtest_preset: str = "light"
    latency_samples: int = Field(default=4, ge=2, le=10)
    latency_targets: list[LatencyTarget] = Field(
        default_factory=lambda: [LatencyTarget(**t) for t in DEFAULT_LATENCY_TARGETS]
    )
    # Optional third-party authoritative IP quality API keys
    scamalytics_username: str = ""
    scamalytics_api_key: str = ""
    abuseipdb_api_key: str = ""
    ipqs_api_key: str = ""
    ipinfo_token: str = ""
    retention_days: int = Field(default=30, ge=1, le=365)

    def effective_proxy_url(self) -> str | None:
        if self.proxy_mode == "direct":
            return None
        if self.proxy_mode == "custom":
            norm = normalize_proxy_url(self.proxy_url)
            return norm or None
        if self.proxy_mode == "system":
            sys_proxy = detect_windows_system_proxy()
            return sys_proxy["proxy_url"] or None
        return None

    def public_dict(self) -> dict[str, Any]:
        """Serialize config with secret API keys masked for safe UI display."""
        data = self.model_dump()
        data["has_scamalytics_key"] = bool(self.scamalytics_username.strip() and self.scamalytics_api_key.strip())
        data["has_abuseipdb_key"] = bool(self.abuseipdb_api_key.strip())
        data["has_ipqs_key"] = bool(self.ipqs_api_key.strip())
        data["has_ipinfo_token"] = bool(self.ipinfo_token.strip())
        # Never expose raw secret strings back to browser
        data["scamalytics_api_key"] = ""
        data["abuseipdb_api_key"] = ""
        data["ipqs_api_key"] = ""
        data["ipinfo_token"] = ""
        data["effective_proxy_url"] = self.effective_proxy_url() or ""
        return data
