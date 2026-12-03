<div align="center">

# NetPulse

**100% 本地运行的 AI 遥测与网络诊断聚合面板**
*一站式聚合本机只读 OpenAI Codex × Antigravity 会话统计、本地沙箱基准测试、公开 X 重置公告与多源公开网络/IP/DNS 检测结果——纯本机 `127.0.0.1` 运行。*

[![GitHub Stars](https://img.shields.io/github/stars/leegimi/netpulse?style=flat-square&color=38bdf8)](https://github.com/leegimi/netpulse/stargazers)
[![License: MIT](https://img.shields.io/github/license/leegimi/netpulse?style=flat-square&color=22c55e)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white)](#快速启动)
[![双语界面](https://img.shields.io/badge/UI-English%20%7C%20%E4%B8%AD%E6%96%87-8b5cf6?style=flat-square)](#快速启动)
[![本地只读](https://img.shields.io/badge/Privacy-100%25%20Local%20%7C%20Read--Only-10b981?style=flat-square)](SECURITY.md)

[English README](README.md) · [界面预览](#界面预览) · [快速启动](#快速启动) · [MCP 桥接](#本地-mcp-桥接) · [演示模式](#零隐私演示模式) · [免责声明](#免责声明)

</div>

![NetPulse 双端智商与活额度驾驶舱](docs/preview-dual-cockpit.jpg)

---

## NetPulse 是什么？

NetPulse 是一款**纯本地运行的聚合与可视化仪表盘**（`127.0.0.1` + SQLite），把开发日常用到的两类工具整合到一个界面里：

1. **本机 AI 遥测聚合（OpenAI Codex × Antigravity）**：只读汇总本机已有会话日志中的 Token 计数、档位与额度快照，支持按需运行本地沙箱基准题与聚合 X 公开公告。
2. **公开网络与隐私检测聚合**：统一调用市面上主流的公开检测服务（Cloudflare、`ipapi.is`、`ip-api.com`、`ipwho.is`、`ipinfo.io`、Scamalytics、AbuseIPDB、IPQS、DoH DNSBL、浏览器 STUN）并按时间线记录在本地 SQLite 中。

**本项目绝不抓取浏览器 Cookie、绝不存储对话提示词或代码、绝不向任何第三方服务器回传你的本地数据。**

---

## 核心功能矩阵

| 模块 | 聚合与展示内容 | 数据来源 |
| :--- | :--- | :--- |
| **双端用量与额度视图** | 汇总 5h/周池本地估算用量与快照读数，按模型池隔离统计。 | 本机只读日志（`~/.codex`、`~/.gemini/antigravity`） |
| **被动行为基线统计** | 统计本机元数据中的工具重试率、思考深度与缓存命中率。 | 本机只读元数据（**$0** 额外调用） |
| **5 题本地沙箱基准（`np-canary-v2.1`）** | 手动按需运行的 100 分算法/排障自测，在本机受限 Python AST 沙箱中自动判分。 | 用户手动触发 · 预算护栏 |
| **📡 公开 X 重置公告雷达** | 按需读取 `@thsottiaux` 与 `@_mohansolo` 公开动态，纯本地规则打分与离线粘贴解析。 | 公开 X 镜像（`fxtwitter`/`fixupx`）· **0 Token** |
| **本地 MCP Stdio 桥接** | 通过标准 JSON-RPC 2.0 stdio 向本地 AI Agent 暴露 `get_dual_summary` 与 `run_canary`。 | 仅本地进程通信 |
| **网络/IP/隐私多源聚合** | 代理 vs 直连延迟曲线、Cloudflare 测速与 Bufferbloat 评级、四库 IP 声誉 + 8 源 DNSBL、双通道 DNS + WebRTC STUN 与服务连通性检测。 | 上游公开检测接口与浏览器 STUN |

---

## 界面预览

| 公开 X 重置公告雷达（纯本地零 Token 规则引擎） | 多目标延迟与稳定性曲线（代理 vs 直连对照） |
| :---: | :---: |
| ![官宣重置风向雷达](docs/preview-reset-radar.jpg) | ![节点延迟与稳定性走势](docs/preview-network-latency.jpg) |

| 四大公开 IP 声誉库与 DNSBL 聚合对比 |
| :---: |
| ![IP 四库纯净度](docs/preview-ip-purity.jpg) |

---

## 快速启动

### 环境要求
- Python **3.11+**

### Windows
双击运行 `start.bat`（自动创建 `.venv`、安装依赖并打开 `http://127.0.0.1:8765`）：

```powershell
.\start.bat
```

常用配套脚本：
- `start_bg.bat` — 无窗口后台静默运行
- `stop.bat` — 停止后台服务

### macOS / Linux
```bash
chmod +x start.sh
./start.sh
```

> **中英双语界面**：自动适配浏览器语言，支持顶部 **`🌐 EN / 中文`** 一键无损切换，或访问 `?lang=en` / `?lang=zh`。

---

## 零隐私演示模式

无需读取任何本机日志或真实数据库，直接启动 100% 虚构数据的隔离演示面板（端口 `8766`，退出自动销毁临时库）：

```bash
python scripts/demo_server.py --lang zh
```

---

## 本地 MCP 桥接

内置零依赖 JSON-RPC 2.0 stdio MCP 服务（`python -m netpulse.bridge_mcp`），暴露 `get_dual_summary` 与 `run_canary`：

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

## 隐私与安全原则

- **零凭证抓取**：绝不读取浏览器 Cookie、登录态或 OAuth 密钥。
- **零内容落盘**：仅索引数值型 Token 计数、模型/档位元信息与快照读数，绝不存储提示词或源码。
- **零后台偷跑**：所有联网检测、测速、基准测试与公告抓取均需手动触发。
- **严格本机隔离**：仅监听 `127.0.0.1:8765`，对一切非本机访问返回 `403 Forbidden`，详情见 [SECURITY.md](SECURITY.md)。

---

## 运行测试

```bash
python -m tests.test_core
python -m tests.test_x_reset_radar
```

---

## 免责声明

NetPulse 是一款独立的开源本地数据聚合与可视化工具，依据 [MIT 协议](LICENSE) 按**「现状（AS IS）」**提供，不附带任何明示或暗示的担保。

- 面板中展示的所有网络延迟、IP 声誉/风险评分、DNS、连通性及公开社交动态数据，均直接来源于用户本机环境或对应的第三方公开网站/接口；本项目仅做本地聚合展示，不对任何第三方数据的准确性、实时性、可用性或由此产生的任何判断结果承担责任。
- 本项目与 OpenAI、Google、Anthropic、Cloudflare 或任何第三方 IP/DNS 数据服务商无任何隶属、合作或官方背书关系。
- 用户应自行确保其使用行为遵守所在地区法律法规及所使用平台/服务的条款（ToS）。

## 开源协议

[MIT](LICENSE)
