"""Unified proxy and direct async HTTP client factory."""

from __future__ import annotations

from typing import Literal

import httpx

from .config import MonitorConfig

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


def create_async_client(
    config: MonitorConfig,
    channel: Literal["proxy", "direct"] = "proxy",
    timeout: float = 10.0,
    follow_redirects: bool = True,
    http2: bool = False,
    headers: dict[str, str] | None = None,
) -> httpx.AsyncClient:
    """
    Create an httpx.AsyncClient strictly honoring the requested channel.

    - channel='direct': always bypasses environment and configured proxy (trust_env=False, proxy=None).
    - channel='proxy': routes through the effective configured proxy (or OS network if mode=='direct').
    """
    merged_headers = {"User-Agent": BROWSER_UA}
    if headers:
        merged_headers.update(headers)

    client_timeout = httpx.Timeout(
        connect=min(timeout, 8.0),
        read=timeout,
        write=timeout,
        pool=min(timeout, 8.0),
    )

    if channel == "direct":
        return httpx.AsyncClient(
            proxy=None,
            trust_env=False,
            timeout=client_timeout,
            follow_redirects=follow_redirects,
            headers=merged_headers,
            http2=http2,
        )

    proxy_url = config.effective_proxy_url()
    if proxy_url:
        return httpx.AsyncClient(
            proxy=proxy_url,
            trust_env=False,
            timeout=client_timeout,
            follow_redirects=follow_redirects,
            headers=merged_headers,
            http2=http2,
        )

    # Fallback when proxy_mode == "direct" (TUN mode) or "system" without registry proxy
    return httpx.AsyncClient(
        proxy=None,
        trust_env=(config.proxy_mode == "system"),
        timeout=client_timeout,
        follow_redirects=follow_redirects,
        headers=merged_headers,
        http2=http2,
    )
