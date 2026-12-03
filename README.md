<div align="center">

# NetPulse

**100% Local AI Telemetry & Network Diagnostics Aggregator**
*Aggregate public network checks, read-only local OpenAI Codex × Antigravity session stats, sandboxed benchmark runs, and public X reset announcements — all in one `127.0.0.1` dashboard.*

[![GitHub Stars](https://img.shields.io/github/stars/leegimi/netpulse?style=flat-square&color=38bdf8)](https://github.com/leegimi/netpulse/stargazers)
[![License: MIT](https://img.shields.io/github/license/leegimi/netpulse?style=flat-square&color=22c55e)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white)](#quick-start)
[![Bilingual UI](https://img.shields.io/badge/UI-English%20%7C%20%E4%B8%AD%E6%96%87-8b5cf6?style=flat-square)](#quick-start)
[![Privacy](https://img.shields.io/badge/Privacy-100%25%20Local%20%7C%20Read--Only-10b981?style=flat-square)](SECURITY.md)

[中文文档 (Chinese)](README_CN.md) · [Screenshots](#screenshots) · [Quick Start](#quick-start) · [MCP Bridge](#local-mcp-bridge) · [Demo Mode](#safe-demo-mode) · [Disclaimer](#disclaimer)

</div>

![NetPulse Dual AI Intelligence & Live Quota Cockpit](docs/preview-dual-cockpit.jpg)

---

## What Is NetPulse?

NetPulse is a **purely local aggregation and visualization dashboard** (`127.0.0.1`, SQLite) that combines two developer diagnostic toolkits into a single interface:

1. **Local AI Telemetry Aggregation (OpenAI Codex × Antigravity)**: Reads numeric token counts and rate-limit snapshots from your existing local telemetry files, runs optional on-demand local benchmark tasks, and aggregates public X status announcements.
2. **Public Network & Privacy Diagnostics Aggregation**: Queries standard public diagnostic services (Cloudflare, `ipapi.is`, `ip-api.com`, `ipwho.is`, `ipinfo.io`, Scamalytics, AbuseIPDB, IPQS, DoH DNSBL, STUN) and displays their results side-by-side with local SQLite history.

**NetPulse does not scrape browser cookies, does not bypass platform controls, does not store prompts/code, and never uploads data to any external server.**

---

## Feature Overview

| Module | What It Aggregates / Displays | Data Source |
| :--- | :--- | :--- |
| **Dual AI Usage & Quota Viewer** | Summarizes local token/USD estimates and 5h/weekly remaining snapshots with model-pool separation. | Local read-only files (`~/.codex`, `~/.gemini/antigravity`) |
| **Passive Telemetry Baseline** | Tracks tool retry rates, reasoning depth, and cache hit ratios from local session metadata. | Local read-only metadata (**$0** extra calls) |
| **5-Task Local Benchmark (`np-canary-v2.1`)** | Manual on-demand 100-point algorithmic/debugging self-test graded locally in a restricted Python AST sandbox. | User-triggered CLI run · Budget-capped |
| **Public X Reset Radar** | Manual on-demand reader for public posts from `@thsottiaux` & `@_mohansolo` using a pure local rule engine + offline paste mode. | Public X mirrors (`fxtwitter`/`fixupx`) · **0 LLM tokens** |
| **Local MCP Stdio Bridge** | Exposes `get_dual_summary` & `run_canary` to local AI agents via standard JSON-RPC 2.0 stdio. | Local stdio only |
| **Network, IP & Privacy Aggregator** | Split-channel latency (proxy vs. direct), Cloudflare speedtest + bufferbloat (`A+`–`F`), 4-DB IP reputation + 8 DNSBLs, dual-channel DNS + browser WebRTC STUN checks, and service reachability. | Public diagnostic endpoints & browser WebRTC |

---

## Screenshots

| Public X Reset Radar (Zero-Token Local Engine) | Split-Channel Latency & Uptime |
| :---: | :---: |
| ![Official Reset Radar](docs/preview-reset-radar.jpg) | ![Node Latency & Stability Trend](docs/preview-network-latency.jpg) |

| 4-Source IP Reputation & DNSBL Aggregator |
| :---: |
| ![4-Source IP Purity](docs/preview-ip-purity.jpg) |

---

## Quick Start

### Prerequisites
- Python **3.11+**

### Windows
Double-click `start.bat` (auto-creates `.venv`, installs dependencies, and opens `http://127.0.0.1:8765`):

```powershell
.\start.bat
```

Additional Windows helpers:
- `start_bg.bat` — Silent background launch via `pythonw.exe`
- `stop.bat` — Stop background server

### macOS / Linux
```bash
chmod +x start.sh
./start.sh
```

### Manual Launch (Any OS)
```bash
python3 -m venv .venv
source .venv/bin/activate   # Windows: .\.venv\Scripts\activate
pip install -r requirements.txt
python run.py --port 8765
```

> **Bilingual UI**: Automatically matches your browser locale (`English` / `中文`). Switch anytime via the top-right **`🌐 EN / 中文`** toggle or `?lang=en` / `?lang=zh`.

---

## Safe Demo Mode

Preview the UI with **100% synthetic data** (RFC 5737 test IPs, isolated temporary SQLite DB, empty telemetry folders — never touches your real logs or `./data/netpulse.db`):

```bash
python scripts/demo_server.py --lang en
```

Opens at `http://127.0.0.1:8766/?lang=en` and wipes the temporary database on exit.

---

## Local MCP Bridge

NetPulse includes a zero-dependency **Model Context Protocol (MCP)** stdio server (`python -m netpulse.bridge_mcp`) exposing `get_dual_summary` and `run_canary`:

```json
{
  "mcpServers": {
    "netpulse": {
      "command": "python",
      "args": ["-m", "netpulse.bridge_mcp"],
      "cwd": "/path/to/netpulse"
    }
  }
}
```

---

## Privacy & Localhost Isolation

- **Zero Credential Scraping**: Never reads browser cookies, session tokens, or OAuth secrets.
- **Zero Prompt Storage**: Only numeric token counts, model/effort metadata, and rate-limit snapshots are stored locally.
- **Zero Background Cloud Polling**: Network probes, speedtests, benchmarks, and public X fetches are strictly manual triggers.
- **Strict Localhost Binding**: Serves strictly on `127.0.0.1:8765` and blocks all non-loopback HTTP requests with `403 Forbidden`. See [SECURITY.md](SECURITY.md).

---

## Running Tests

All unit and integration tests run offline in isolated temporary directories:

```bash
python -m tests.test_core
python -m tests.test_x_reset_radar
```

---

## Disclaimer

NetPulse is an independent, open-source local aggregation and visualization tool provided **"AS IS"** under the [MIT License](LICENSE), without warranty of any kind.

- All network, IP reputation, DNS, reachability, and public post data displayed in NetPulse are retrieved directly from your local environment or the respective third-party public services. NetPulse makes no guarantees regarding the accuracy, completeness, or availability of any third-party data or estimates.
- NetPulse is not affiliated with, endorsed by, or sponsored by OpenAI, Google, Anthropic, Cloudflare, or any IP/DNS data provider.
- Users are solely responsible for ensuring their usage complies with all applicable laws and the Terms of Service of the platforms and APIs they use.

## License

[MIT](LICENSE)
