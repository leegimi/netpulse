"""Entry point to launch the NetPulse web dashboard."""

from __future__ import annotations

import argparse
import os
import sys
import threading
import time
import webbrowser
from pathlib import Path

import uvicorn


def _ensure_streams_for_pythonw() -> None:
    """When launched via pythonw.exe (no console), sys.stdout/stderr are None and uvicorn logging crashes on isatty()."""
    if sys.stdout is None or sys.stderr is None:
        log_dir = Path(__file__).resolve().parent / "data"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_fh = open(log_dir / "netpulse_server.log", "a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = log_fh
        if sys.stderr is None:
            sys.stderr = log_fh


def _open_browser_later(url: str) -> None:
    time.sleep(1.2)
    try:
        webbrowser.open(url)
    except Exception:
        pass


def main() -> None:
    _ensure_streams_for_pythonw()
    parser = argparse.ArgumentParser(description="NetPulse 网络节点质量与稳定性监控面板")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址 (默认 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="监听端口 (默认 8765)")
    parser.add_argument("--no-browser", action="store_true", help="启动时不自动打开浏览器")
    args = parser.parse_args()

    bind_host = args.host
    os.environ["NETPULSE_BIND_HOST"] = bind_host
    os.environ["NETPULSE_BIND_PORT"] = str(args.port)

    url = f"http://127.0.0.1:{args.port}"
    print("======================================================")
    print("  NetPulse 网络节点质量与稳定性监控面板")
    print(f"  本机面板: {url}")
    print("  按 Ctrl+C 停止服务（或运行 stop.bat 停止后台服务）")
    print("======================================================")

    if not args.no_browser:
        threading.Thread(target=_open_browser_later, args=(url,), daemon=True).start()

    uvicorn.run(
        "netpulse.app:app",
        host=bind_host,
        port=args.port,
        log_level="info",
        use_colors=False,
    )


if __name__ == "__main__":
    main()
