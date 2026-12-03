/* NetPulse Lossless ZH <-> EN Bilingual Layer (Full-Site Coverage)
 * - Auto-detects browser locale on first visit (non-zh defaults to English)
 * - Supports ?lang=en / ?lang=zh URL override and localStorage persistence
 * - Lossless WeakMap caching for instant, reversible live DOM switching
 */
(() => {
  "use strict";

  const STORAGE_KEY = "netpulse_lang";
  const TITLE_ZH = "NetPulse · 节点质量与 AI 透明监测台";
  const TITLE_EN = "NetPulse · Local AI Telemetry & Network Integrity Dashboard";

  const EXACT_MAP = new Map([
    // Topbar & Navigation
    ["NetPulse · 节点质量与 AI 透明监测台", TITLE_EN],
    ["我的主力节点", "Primary Node"],
    ["正在连接本地监控服务...", "Connecting to local monitor..."],
    ["一键全面体检", "Full Audit"],
    ["并发运行延迟、IP纯净度、DNS泄露、AI与解锁体检", "Run latency, IP purity, DNS leak, AI & unlock checks concurrently"],
    ["延迟采样", "Ping Now"],
    ["导出报告", "Export MD"],
    ["🌙 暗色", "🌙 Dark"],
    ["☀️ 浅色", "☀️ Light"],
    ["切换浅色 / 暗色主题", "Toggle Light / Dark Theme"],
    ["⚙ 设置", "⚙ Settings"],
    ["SSE 实时连接状态", "SSE Live Connection"],
    ["主导航", "Main Navigation"],
    ["总览驾驶舱", "Overview"],
    ["AI 监测台", "AI Telemetry"],
    ["网络与测速", "Network & Speed"],
    ["IP 纯净度", "IP Purity"],
    ["隐私与解锁", "Privacy & Unlock"],
    ["本地后端已断开（请保持 start.bat 开启，或双击 start_bg.bat 无窗口后台运行）", "Local backend disconnected (keep start.bat / start.sh running)"],

    // Dual AI Cockpit (Overview Hero)
    ["双端智商 & 活额度驾驶舱（Antigravity × Codex）", "Dual AI Intelligence & Live Quota Cockpit (Antigravity × Codex)"],
    ["正在读取本机账本", "Reading local ledger"],
    ["📡 查重置风向", "📡 Reset Radar"],
    ["📡 抓取中…", "📡 Fetching…"],
    ["🧪 双端同题盲考", "🧪 Dual Blind Exam"],
    ["🔄 立即同步", "🔄 Sync Now"],
    ["Antigravity / 反重力", "Antigravity"],
    ["🔵 基线积累中", "🔵 Building Baseline"],
    ["🟢 满血正常", "🟢 Full Strength"],
    ["🟢 表现正常", "🟢 Healthy"],
    ["🟢 未降智", "🟢 Normal"],
    ["🟡 轻微波动", "🟡 Minor Drift"],
    ["🟡 盲考波动（待复测）", "🟡 Exam Fluctuation (Retest)"],
    ["🟡 日常手感预警", "🟡 Daily Drift Warning"],
    ["🟡 额度偏紧", "🟡 Quota Running Low"],
    ["🔴 疑似降智", "🔴 Degradation Alert"],
    ["🔴 确认真降智", "🔴 Confirmed Degradation"],
    ["🔴 行为异常", "🔴 Behavioral Anomaly"],
    ["🔴 疑似暗砍", "🔴 Possible Quota Shrinkage"],
    ["🔴 额度折算下降", "🔴 Quota Value Drop"],
    ["正在读取日常表现与额度。", "Loading daily telemetry and quota snapshots."],
    ["等待本机模型记录", "Waiting for local model records"],
    ["等待读取本机模型", "Waiting for local model"],
    ["等待读取额度", "Waiting for quota"],
    ["暂无主对话模型", "No main-chat model yet"],
    ["5 题盲考实测", "5-Task Blind Exam"],
    ["🧪 5 题盲考实测", "🧪 5-Task Blind Exam"],
    ["🧪 考它 5 题", "🧪 Run 5-Task Exam"],
    ["盲考中…", "Running Exam…"],
    ["五项盲考结果", "5-Task Blind Exam Breakdown"],
    ["边界算法", "Edge Algo"],
    ["多约束推演", "Constraint Logic"],
    ["找 Bug 补丁", "Bug Patch"],
    ["状态机追踪", "State Machine"],
    ["严遵规则", "Strict Rules"],
    ["工具一次过", "1st-Try Tools"],
    ["不反复改稿", "Low Rewrites"],
    ["思考扎实", "Reasoning Depth"],
    ["不断链", "No Drops"],
    ["不断线", "No Drops"],
    ["响应不卡", "Fast Response"],
    ["反重力日常表现", "Antigravity Daily Telemetry"],
    ["Codex 日常表现", "Codex Daily Telemetry"],
    ["待采样", "Pending"],
    ["待校准", "Uncalibrated"],
    ["待检测", "Not Checked"],
    ["待监测", "Not Checked"],
    ["待体检", "Not Checked"],
    ["待扫码", "Awaiting Scan"],
    ["待扫码实测", "Awaiting Scan"],
    ["待检", "Pending"],
    ["待测", "Pending"],
    ["待读取", "Pending"],
    ["待刷新", "Pending"],
    ["待刷新AI体检", "Pending AI Audit"],
    ["待重试", "Retry"],
    ["待配置 Key", "Key Needed"],
    ["待配置局域网", "LAN Off"],
    ["暂不可用", "Unavailable"],
    ["尚未检测", "Not Checked"],
    ["尚未测", "Not Tested"],
    ["未测", "Untested"],
    ["未知", "Unknown"],
    ["未获取", "Unavailable"],
    ["未配置 API Key", "API Key Not Set"],
    ["配置 API Key", "Set API Key"],
    ["去填 Key", "Add Key"],
    ["去填 Token", "Add Token"],
    ["免费申请 ↗", "Get Free Key ↗"],
    ["查看详情 ↗", "Details ↗"],
    ["查看原文 ↗", "Source ↗"],
    ["5 小时额度", "5-Hour Quota"],
    ["5 小时", "5-Hour"],
    ["5小时窗口", "5h Window"],
    ["5 小时滚动额度窗口", "5-Hour Rolling Quota Window"],
    ["每周额度", "Weekly Quota"],
    ["每周", "Weekly"],
    ["每周窗口", "Weekly Window"],
    ["每周 7 天总额度窗口", "7-Day Weekly Quota Window"],
    ["自然周", "Calendar Week"],
    ["周", "Week"],
    ["周池", "Weekly Pool"],
    ["额度待同步", "Awaiting sync"],
    ["重置时间待同步", "Reset time pending"],
    ["已到重置时间 · 等待新读数", "Reset reached · awaiting next reading"],
    ["上周期已过期 · 请同步", "Previous cycle expired · sync needed"],
    ["本机消耗 · API 等值", "Local Spend · API Equivalent"],
    ["本机消耗 · API 等值与 Codex 积分", "Local Spend · API Equiv & Codex Credits"],
    ["近 5h", "Last 5h"],
    ["近 24h", "Last 24h"],
    ["近 7 天", "Last 7d"],
    ["累计", "All-Time"],
    ["📡 官宣重置风向", "📡 Official Reset Radar"],
    ["⚪ 待查询", "⚪ Not Checked"],
    ["🟢 已官宣重置", "🟢 Reset Confirmed"],
    ["🟢 极高概率重置", "🟢 High Reset Odds"],
    ["🟡 疑似重置风向", "🟡 Possible Reset"],
    ["⚪ 暂无重置信号", "⚪ No Reset Signal"],
    ["尚未抓取", "Not fetched"],
    ["重抓", "Refresh"],
    ["原帖", "Post"],
    ["转帖", "Repost"],
    ["原帖 ↗", "Post ↗"],
    ["原文 ↗", "Source ↗"],
    ["展开专业统计证据", "Show Detailed Statistical Evidence"],
    ["📌 同步剩余 %", "📌 Sync Remaining %"],
    ["📌 同步云端额度", "📌 Sync Cloud Quota"],
    ["手动录入", "Manual Entry"],
    ["存入当前云端额度读数", "Save Cloud Quota Reading"],
    ["填入云端剩余百分比，或粘贴 /usage 读数。", "Enter remaining cloud % or paste /usage output."],
    ["粘贴 /usage 读数", "Paste /usage output"],
    ["额度及重置文本", "Quota & Reset Text"],
    ["距重置分钟（选填）", "Minutes to Reset (optional)"],
    ["距回血分钟 (双点可留空)", "Mins to Reset (optional for 2-point)"],
    ["当前剩余 % (0~100)", "Remaining % (0–100)"],
    ["纯本地规则研判 · 0 Token 消耗", "100% local rule engine · 0 LLM tokens"],
    ["即时研判", "Analyze Now"],
    ["暂无已抓贴文，可点上方「重抓」或在下方粘贴原帖文本研判。", "No fetched posts yet. Click Refresh above or paste post text below."],
    ["点击「📡 查重置风向」拉取负责人最新动态。", "Click \"Reset Radar\" to fetch the latest official announcements."],
    ["备用：粘贴 X 贴文内容（例如 Global reset tomorrow around 4pm PST），零联网即时算概率与北京时间", "Fallback: paste X post text (e.g. Global reset tomorrow around 4pm PST) for offline probability & ETA"],
    ["Codex 官方读数", "Codex Official"],
    ["Codex 官方实时读数", "Codex Live Official"],
    ["本机增量 + 云端锚点", "Local Delta + Cloud Anchor"],
    ["云端锚点", "Cloud Anchor"],
    ["已观测", "Observed"],
    ["已校准", "Calibrated"],
    ["估算", "Estimated"],
    ["仅锚点", "Anchor Only"],
    ["读数已过期", "Stale"],
    ["本地日志已连接", "Local logs connected"],
    ["本地 Codex 已连接", "Local Codex connected"],
    ["数据桥离线", "Bridge offline"],
    ["轮次待估", "Turns est. pending"],
    ["燃速采样中", "Sampling burn rate"],
    ["每 1% 待校准", "$/1% pending"],
    ["⚠️ 疑似暗砍额度", "⚠️ Possible Quota Shrinkage"],
    ["有效额度折算下降", "Effective Quota Value Dropped"],
    ["额度池放宽", "Quota Pool Expanded"],
    ["含金量稳定", "Quota Value Stable"],
    ["本窗口内充裕（重置前不会耗尽）", "Plenty of headroom before reset"],
    ["点击「同步剩余 %」读取当前周期", "Click \"Sync Remaining %\" to read current cycle"],
    ["点击「考它 5 题」开始", "Click \"Run 5-Task Exam\" to start"],
    ["可以按平时的节奏继续工作", "Safe to continue normal workflow"],
    ["可同步最新额度后安排较长任务", "Sync latest quota before long tasks"],
    ["建议换会话或档位，并检查网络节点", "Switch session/effort and check your exit node"],
    ["建议复核档位，观察下一组对话", "Verify effort tier and monitor next turns"],
    ["建议留意重置时间，给较长的任务预留额度", "Watch reset countdown and reserve quota for long tasks"],
    ["建议核对同档位的云端额度与最近消耗", "Compare cloud quota against recent local spend"],
    ["等待本机行为样本", "Waiting for local behavior samples"],
    ["已按上下文规模匹配基线", "Baseline matched by context size"],
    ["匹配样本不足时参考同模型档位整体基线", "Using same-tier baseline until more samples arrive"],
    ["档位校准", "Tier Calibration"],
    ["档位标尺（可选）", "Tier Benchmark (Optional)"],
    ["校准 Low", "Calibrate Low"],
    ["校准 Medium", "Calibrate Medium"],
    ["校准 XHigh", "Calibrate XHigh"],
    ["单点推算", "Single-Point Est."],
    ["单点回推", "Single-Point Est."],
    ["双点差分", "2-Point Delta"],
    ["高置信 (Δ≥20%)", "High Conf (Δ≥20%)"],
    ["中置信 (Δ≥10%)", "Med Conf (Δ≥10%)"],
    ["5h 加权满额 ≈", "5h Weighted Full Pool ≈"],
    ["周池加权满额 ≈", "Weekly Weighted Pool ≈"],
    ["🔥 欧皇超大周池", "🔥 Huge Weekly Pool"],
    ["✨ 丰厚主力周池", "✨ Generous Weekly Pool"],
    ["✓ 标准周池", "✓ Standard Weekly Pool"],
    ["偏紧 / 需核对跨设备", "Tight / Check Multi-Device"],
    ["🔥 欧皇顶级 5h 池", "🔥 Top-Tier 5h Pool"],
    ["✨ 高含金量 5h 池", "✨ High-Value 5h Pool"],
    ["✓ 标准 5h 池", "✓ Standard 5h Pool"],
    ["偏紧或含跨设备消耗", "Tight / Multi-Device Spend"],
    ["收集满 3 组以上 Δ%≥10% 的跨周期校准区间（同周期记前后两点最准）后，自动对比早期基线与近期均值，精准抓出谷歌是否暗砍额度。", "Once 3+ cross-cycle calibration intervals (Δ%≥10%) are collected, early baselines are automatically compared against recent averages to detect silent quota shrinkage."],
    ["记录一次当前云端剩余 % 后即可自动换算满额刀乐价值。", "Record a remaining cloud % snapshot to estimate full-pool API USD value."],
    ["有效消耗金额不足，请继续积累跨周期样本。", "Not enough billable spend yet — keep collecting cross-cycle samples."],
    ["无消耗", "No spend"],
    ["时区", "Timezone"],
    ["1. Google 归属与风控（防送中）", "1. Google Region & Captcha Risk"],
    ["2. 真实模型与思考档位", "2. Actual Model & Effort Tier"],
    ["2. 真实模型与思考档位一致性", "2. Model & Effort Tier Consistency"],
    ["3. 思考链触发率与限流健康度", "3. Reasoning Depth & Rate-Limit Health"],
    ["4. 5h 刀乐消耗与缓存失血", "4. 5h USD Spend & Cold Cache Rebills"],
    ["无本地日志", "No Local Logs"],
    ["样本不足", "Low Samples"],
    ["归属待复测", "Region Unverified"],
    ["疑似送中!", "CN Region Redirect!"],
    ["触发验证码", "Captcha Triggered"],
    ["起点快照", "Start Snapshot"],
    ["补录 %", "Backfill %"],
    ["补录本段 5h 结束时的云端剩余 %", "Backfill cloud remaining % at end of this 5h window"],
    ["只试算展示小票，绝不写入数据库", "Preview calculation only — does not write to database"],
    ["🔍 试算预览（未入库）", "🔍 Preview Only (Not Saved)"],
    ["采样积累中", "Sampling"],
    ["额度已满", "Full"],
    ["偏紧", "Tight"],
    ["留意余量", "Watch Quota"],
    ["留意消耗", "Watch Spend"],

    // Overview Quick Summary Cards & Toolbox
    ["快捷入口与当前巡检摘要", "Quick Access & Current Audit Summary"],
    ["按场景分流查看详情，告别单页无尽滚动。", "Jump directly into focused diagnostics without endless scrolling."],
    ["实时延迟与 24h 稳定度", "Live Latency & 24h Stability"],
    ["最新带宽与拥塞评级", "Latest Speed & Bufferbloat"],
    ["代理出口 IP 与风控", "Exit IP & Risk Score"],
    ["隐私防泄露（DNS + WebRTC）", "Privacy Leaks (DNS + WebRTC)"],
    ["前往「网络与测速」测速", "Open Network & Speed"],
    ["按需网络与环境诊断工具箱", "On-Demand Network & Environment Toolbox"],
    ["🔧 按需网络与环境诊断工具箱", "🔧 On-Demand Network & Environment Toolbox"],
    ["IP 四库", "4-DB IP"],
    ["DNS 泄露", "DNS Leak"],
    ["事件流", "Events"],
    ["稳定度", "Stability"],
    ["节点稳定", "Stable"],
    ["存在波动", "Fluctuating"],
    ["仅 IPv4", "IPv4 Only"],
    ["AI 透明监测速览", "AI Telemetry Snapshot"],
    ["进入 AI 监测台 →", "Open AI Telemetry →"],
    ["一屏掌握三大平台状态与双端降智/额度水位；点击任意卡片直达深度监测面板。", "At-a-glance status across AI platforms, degradation baselines, and quota health."],
    ["AI 友好度总览", "AI Readiness"],
    ["GPT / Codex 降智与额度", "GPT / Codex Telemetry"],
    ["Antigravity 反重力", "Antigravity"],
    ["最近异常与节点事件", "Recent Alerts & Node Events"],
    ["出口漂移、断连恢复、DNS 泄露与风控变化告警。", "IP drift, outage recovery, DNS leak, and risk change alerts."],
    ["运行平稳，暂无异常事件记录", "Running smoothly — no alert events yet"],
    ["延迟测速", "Latency & Speed"],
    ["📈 延迟走势与测速", "📈 Latency & Speedtest"],
    ["🛡️ IP 四库纯净度", "🛡️ 4-DB IP Purity"],
    ["🔒 DNS / WebRTC & 解锁", "🔒 DNS / WebRTC & Unlock"],
    ["🧠 AI 专项友好度", "🧠 AI Readiness"],
    ["查看 24h/7d 延迟曲线、多目标矩阵与 Bufferbloat", "24h/7d latency trends, multi-target matrix & Bufferbloat"],
    ["Scamalytics / AbuseIPDB / IPQS / IPinfo 与 DNSBL", "Scamalytics, AbuseIPDB, IPQS, IPinfo & DNSBL"],
    ["对比代理 DNS、本机 DNS 与浏览器 STUN", "Compare proxy DNS, local DNS & browser STUN"],
    ["ChatGPT / Claude / Google 官方归属与双栈审计", "ChatGPT, Claude & Google region + dual-stack audit"],
    ["Sentinel PoW · 真实模型 · 5h/周额度", "Sentinel PoW · Actual Model · 5h/Weekly Quota"],
    ["Google 归属 · 真实档位 · 缓存失血", "Google Region · Effort Tier · Cache Rebill"],
    ["四域出口一致 · 10 项大陆信号", "4-Domain Exit Match · 10-Point Hygiene"],
    ["共享同源出口 · 实机时区/语言/IPv6", "Shared Exit IP · Device TZ / Locale / IPv6"],

    // Network & Speedtest Tab
    ["节点延迟与稳定性走势", "Node Latency & Stability Trend"],
    ["持续监测多目标延迟、抖动与丢包，并与本地直连基准同屏对比。", "Track multi-target latency, jitter, and packet loss side-by-side with your direct ISP baseline."],
    ["1小时", "1h"],
    ["6小时", "6h"],
    ["24小时", "24h"],
    ["7天", "7d"],
    ["立即采样", "Sample Now"],
    ["窗口采样", "Samples"],
    ["可用率", "Uptime"],
    ["平均延迟", "Avg Latency"],
    ["P95 延迟", "P95 Latency"],
    ["平均抖动", "Avg Jitter"],
    ["平均丢包", "Avg Loss"],
    ["IP 漂移", "IP Drifts"],
    ["代理平均延迟 (ms)", "Proxy Avg (ms)"],
    ["本机直连基准 (ms)", "Direct Baseline (ms)"],
    ["代理抖动 (ms)", "Proxy Jitter (ms)"],
    ["丢包 / 断连", "Loss / Outage"],
    ["代理", "Proxy"],
    ["代理 Proxy", "Proxy"],
    ["直连", "Direct"],
    ["直连基准", "Direct Baseline"],
    ["带宽测速与负载延迟（Bufferbloat）", "Bandwidth Speedtest & Loaded Latency (Bufferbloat)"],
    ["基于 Cloudflare 多线程测速，同步测量满载拥塞膨胀；默认手动触发节省流量。", "Multi-threaded Cloudflare throughput + bufferbloat grading; manual-only to save data."],
    ["省流 ~8MB", "Light ~8MB"],
    ["省流档 (~8 MB / 次，推荐)", "Light (~8 MB / run, recommended)"],
    ["标准 ~25MB", "Standard ~25MB"],
    ["标准档 (~25 MB / 次)", "Standard (~25 MB / run)"],
    ["精准 ~60MB", "Full ~60MB"],
    ["▶ 开始测速", "▶ Run Speedtest"],
    ["准备测速...", "Ready to test..."],
    ["测速中...", "Testing..."],
    ["下载速度", "Download"],
    ["上传速度", "Upload"],
    ["空载延迟 / 抖动", "Idle Latency / Jitter"],
    ["负载延迟膨胀（Bufferbloat）", "Loaded Latency (Bufferbloat)"],
    ["空载基线", "Idle Base"],
    ["下载满载", "Under Download"],
    ["上传满载", "Under Upload"],
    ["满载延迟越接近空载基线，说明节点带宽余量越充足。", "Closer loaded latency to idle baseline indicates cleaner headroom."],
    ["表现优秀：满载传输几乎不影响交互延迟。", "Excellent: loaded traffic barely affects interactive latency."],
    ["表现良好：大流量下载时延迟轻微上升。", "Good: slight latency rise under heavy downloads."],
    ["存在明显拥塞膨胀：高负载时延迟飙升，说明节点带宽或队列较紧张。", "Noticeable bufferbloat: latency spikes under load."],
    ["历史测速记录", "Speedtest History"],
    ["暂无测速记录", "No speedtest history yet"],
    ["时间", "Time"],
    ["下行", "Down"],
    ["上行", "Up"],
    ["下行 ↓", "Down ↓"],
    ["上行 ↑", "Up ↑"],
    ["拥塞", "Grade"],
    ["流量", "Data"],
    ["评级 --", "Grade --"],

    // IP Purity Tab
    ["四大权威风控库横向对照", "4-Source Authoritative IP Risk Comparison"],
    ["同屏对比 Scamalytics、AbuseIPDB、IPQS 与 IPinfo，支持输入任意 IP 即时穿透查询。", "Compare Scamalytics, AbuseIPDB, IPQS & IPinfo side-by-side or inspect any custom IP."],
    ["查任意 IP (留空查当前出口)", "Inspect any IP (blank = current exit)"],
    ["四库查询", "Lookup"],
    ["🔑 配置 Key", "🔑 API Keys"],
    ["重新检测 IP", "Recheck IP"],
    ["IP 多源属性与原生校验", "Multi-Source IP Attributes & Native Verification"],
    ["交叉比对家宽/机房与原生/广播属性，完整评分透明可审计。", "Cross-verify residential vs. datacenter and native vs. broadcast ownership transparently."],
    ["代理出口 IPv4", "Proxy Exit IPv4"],
    ["代理 IPv6 出口", "Proxy Exit IPv6"],
    ["代理出口 IPv6 出口", "Proxy Exit IPv6"],
    ["本机直连 IPv4", "Direct Local IPv4"],
    ["未启用 / 仅 IPv4", "Disabled / IPv4 Only"],
    ["PTR: 无反向解析记录", "PTR: No reverse DNS record"],
    ["组织 / ISP", "Org / ISP"],
    ["ASN 注册国 / 类型", "ASN Country / Type"],
    ["网段滥用率", "Subnet Abuse Rate"],
    ["CF 落地节点", "CF Edge PoP"],
    ["路由前缀", "Route Prefix"],
    ["出口 IP", "Exit IP"],
    ["地区 / 类型", "Region / Type"],
    ["归属地", "Location"],
    ["IP 类型", "IP Type"],
    ["原生 / 广播", "Native / Broadcast"],
    ["风控分", "Risk Score"],
    ["纯净分", "Purity Score"],
    ["黑名单", "DNSBL"],
    ["纯净度评分明细", "Purity Score Breakdown"],
    ["展开风险标记、跨库地理一致性与评分明细", "Show risk flags, cross-DB geo consistency & breakdown"],
    ["DNSBL 黑名单 & IP 漂移历史", "DNSBL Blacklists & IP Drift History"],
    ["DoH 实时查询主流黑名单，追踪出口 IP 是否稳定不漂移。", "Live DoH blacklist queries and exit IP drift history."],
    ["出口 IP 变更历史", "Exit IP Change History"],
    ["点击复制 IP", "Click to copy IP"],
    ["等待执行 IP 体检...", "Waiting for IP check..."],
    ["等待获取 IP 归属与运营商...", "Waiting for IP geo & ISP..."],
    ["暂无评分明细", "No score breakdown yet"],
    ["暂无多源投票数据", "No multi-source consensus data yet"],
    ["权威 ASN / 地理库", "Authoritative ASN / Geo DB"],
    ["滥用置信度", "Abuse Confidence"],
    ["滥用记录", "Abuse Reports"],
    ["近期滥用", "Recent Abuse"],
    ["外部黑名单", "External Blacklist"],
    ["公开实时", "Live Public"],
    ["公开接口", "Public API"],
    ["官方 API", "Official API"],
    ["官方 Token", "Official Token"],
    ["填入免费 Key 即可接入全球企业蜜罐举报数据（免费 1,000 次/天）", "Add a free API key for global honeypot abuse data (1,000 req/day free)"],
    ["填入免费 Key 解锁商业 Fraud Score 与住宅代理池检测（免费 5,000 次/月）", "Add a free API key for commercial Fraud Score & proxy detection (5,000 req/mo free)"],
    ["免费公开接口可能限流，填入免费 Token 享 50,000 次/月", "Public endpoint may rate-limit; add a free token for 50,000 req/mo"],
    ["0~24 为低风险", "0–24 = Low Risk"],
    ["0% 为零举报", "0% = Zero Reports"],
    ["<30 为极低风险", "<30 = Very Low Risk"],
    ["家宽", "Residential"],
    ["住宅家宽", "Residential ISP"],
    ["非机房 ISP", "Non-IDC ISP"],
    ["机房", "Datacenter"],
    ["机房 IDC", "Datacenter IDC"],
    ["机房 IP", "Datacenter IP"],
    ["移动网络", "Mobile Network"],
    ["移动蜂窝网络", "Mobile Carrier"],
    ["本地运营商", "Local ISP"],
    ["未知运营商", "Unknown ISP"],
    ["Tor 出口", "Tor Exit"],
    ["低风险", "Low Risk"],
    ["中风险", "Medium Risk"],
    ["高风险", "High Risk"],
    ["正常 · 低风险", "Normal · Low Risk"],

    // Privacy & Unlock Tab
    ["双通道 DNS 泄露、STUN 实测与流媒体解锁矩阵", "Dual-Channel DNS Leak, WebRTC STUN & Unlock Matrix"],
    ["双通道 DNS 泄露检测", "Dual-Channel DNS Leak Test"],
    ["对比代理通道与本机系统直连 DNS 及 EDNS 网段。", "Compare proxy tunnel DNS vs. local system DNS & EDNS subnets."],
    ["检测 DNS", "Test DNS"],
    ["代理通道 DNS（核心）", "Proxy Tunnel DNS (Primary)"],
    ["本机系统直连 DNS（对照）", "Local Direct DNS (Baseline)"],
    ["尚未运行 DNS 泄露检测", "DNS leak test not run yet"],
    ["点击右上角按钮开始双通道实测。", "Click the button above to start dual-channel testing."],
    ["全链路 DNS 零泄露", "Zero DNS Leaks"],
    ["全链路零泄露", "Zero Leaks"],
    ["代理无泄露", "Proxy Clean"],
    ["代理安全 · 本机直连", "Proxy Clean · Local Direct"],
    ["常规代理域安全", "Standard Proxy Domains Safe"],
    ["仅冷门域预解析", "Rare Domain Pre-Resolve Only"],
    ["冷门域 GEOIP 预解析", "GeoIP Pre-Resolve"],
    ["国内 DNS 泄露", "Domestic DNS Leak"],
    ["ECS 泄露", "ECS Leak"],
    ["未捕获到解析器", "No resolvers captured"],
    ["⚠️ 检测到真实 DNS 泄露！", "⚠️ Real DNS Leak Detected!"],
    ["检测到 DNS 泄露！", "DNS Leak Detected!"],
    ["浏览器 WebRTC STUN 泄露检测", "Browser WebRTC STUN Leak Test"],
    ["实时 ICE 探测 UDP 通道是否绕过代理暴露真实公网 IP。", "Probe UDP ICE candidates directly in-browser to catch proxy bypasses."],
    ["自动与后端测得的本机直连 IP 及代理出口 IP 交叉比对。", "Automatically cross-checked against your direct & proxy exit IPs."],
    ["检测 WebRTC", "Test WebRTC"],
    ["准备运行浏览器端 WebRTC 检测", "Ready to run in-browser WebRTC test"],
    ["点击「检测 WebRTC」开始探测", "Click \"Test WebRTC\" to start probing"],
    ["捕获到的 ICE 候选地址", "Captured ICE Candidates"],
    ["WebRTC: 待检测", "WebRTC: Pending"],
    ["WebRTC: 安全", "WebRTC: Safe"],
    ["WebRTC: 泄露公网IP", "WebRTC: Public IP Leak"],
    ["WebRTC 安全（已通过代理出口）", "WebRTC Safe (Routed via Proxy)"],
    ["WebRTC 安全（未暴露公网 IP）", "WebRTC Safe (No Public IP Exposed)"],
    ["WebRTC 泄露真实 IP！", "WebRTC Leaked Real IP!"],
    ["WebRTC 探测受浏览器策略限制", "WebRTC Probing Restricted by Browser"],
    ["浏览器已禁用 WebRTC", "WebRTC Disabled by Browser"],
    ["mDNS 匿名保护", "mDNS Anonymized"],
    ["局域网 IP", "LAN IP"],
    ["公网 IP", "Public IP"],
    ["真实直连 IP 泄露", "Real Direct IP Leak"],
    ["堵住 WebRTC 泄露", "Fix WebRTC Leak"],
    ["AI 与流媒体解锁 & Google 送中检测", "AI & Streaming Unlock + Google Region Check"],
    ["实测当前出口 IP 对主流 AI 平台、流媒体与 Google 地区的实际解锁状态。", "Test live unlock status for ChatGPT, Claude, Gemini, Netflix, Disney+, YouTube & TikTok."],
    ["检测解锁", "Test Unlock"],
    ["暂无检测数据，点击「检测解锁」开始测试", "No results yet — click \"Test Unlock\" to run"],
    ["已解锁", "Unlocked"],
    ["未解锁", "Blocked"],
    ["受限", "Restricted"],
    ["正常可达", "Reachable"],
    ["免验证", "No Captcha"],
    ["零验证码", "Zero Captcha"],
    ["需验证 (机房常见)", "Captcha Required (Common on IDC)"],
    ["风控/送中", "Risk / Region Redirect"],
    ["触发拦截", "Blocked"],
    ["部分可用", "Partial"],

    // AI Monitor Tab (AI Readiness, GPT/Codex, Antigravity, Claude Armor)
    ["AI 专项友好度体检", "AI Platform Readiness Audit"],
    ["实测 OpenAI PoW 难度、三大平台出口一致性、Google 官方条款地理库与双栈同源性。", "Audit OpenAI PoW difficulty, cross-platform exit consistency, Google geo & dual-stack."],
    ["🧠 运行 AI 专项体检", "🧠 Run AI Readiness Audit"],
    ["尚未运行 AI 专项体检", "AI readiness audit not run yet"],
    ["点击「运行 AI 专项体检」检测三大 AI 平台对当前 IP 的真实信任度", "Click \"Run AI Readiness Audit\" to test platform trust on your current exit IP"],
    ["查看安全建议与环境提示", "View Security Advice & Environment Tips"],
    ["ChatGPT / OpenAI（防降智）", "ChatGPT / OpenAI (Anti-Degrade)"],
    ["Claude / Anthropic（防封号）", "Claude / Anthropic (Anti-Ban)"],
    ["Google / 反重力 / Gemini", "Google / Antigravity / Gemini"],
    ["OpenAI Sentinel 防降智 PoW 难度", "OpenAI Sentinel PoW Difficulty"],
    ["Google 官方条款归属（反重力核心依据）", "Google Terms Region (Antigravity Key Signal)"],
    ["Google 自研地理库与双栈审计", "Google Geo DB & Dual-Stack Audit"],
    ["Claude 实际落地出口画像", "Claude Effective Exit Profile"],
    ["三域一致", "3-Domain Match"],
    ["出口分裂!", "Split Exit!"],
    ["极宽松 · 不降智", "Very Low · No Degrade"],
    ["高危降智!", "High Degrade Risk!"],
    ["高危警告", "High Risk Alert"],
    ["GPT / Codex 降智与真实模型监测台", "GPT / Codex Degradation & Model Telemetry"],
    ["OpenAI Sentinel PoW、本机 Codex 主对话 vs 子代理模型拆解、CoT 推理深度与 5h/周额度（只读元数据）。", "OpenAI Sentinel PoW, local Codex main vs. subagent model breakdown, CoT depth & 5h/weekly quota (read-only metadata)."],
    ["🔬 立即监测 GPT", "🔬 Audit GPT / Codex"],
    ["尚未运行 GPT / Codex 降智监测", "GPT / Codex audit not run yet"],
    ["等待采集四维诊断指标...", "Waiting for 4D diagnostic metrics..."],
    ["等待读取本机 Codex 额度快照...", "Waiting for local Codex quota snapshots..."],
    ["等待读取本机 Codex 真实调用记录...", "Waiting for local Codex session logs..."],
    ["每 10 分钟后台自动巡检 PoW 难度与本地模型调用记录。", "Checks PoW difficulty & local model call metadata automatically when enabled."],
    ["5 小时 / 每周限额实时水位", "5-Hour / Weekly Live Quota Levels"],
    ["近 7 天真实模型拆解", "7-Day Actual Model Breakdown"],
    ["主对话 CoT 思考深度趋势", "Main-Chat CoT Reasoning Trend"],
    ["展开深度明细：异常模型归因 · 旧线程/429 告警 · Sentinel PoW 历史", "Show Deep Details: Model Attribution · Stale Thread / 429 Alerts · Sentinel PoW History"],
    ["异常模型归因", "Model Fallback Attribution"],
    ["旧线程续聊 & 429 / 回退告警", "Stale Thread & 429 / Fallback Alerts"],
    ["OpenAI Sentinel PoW 历史追踪", "OpenAI Sentinel PoW History"],
    ["暂无主对话推理深度样本", "No main-chat CoT samples yet"],
    ["暂无 PoW 历史记录", "No PoW history yet"],
    ["暂无归因说明", "No attribution notes yet"],
    ["暂无异常回退记录", "No fallback anomalies recorded"],
    ["近 7 天暂无本地 Codex 调用记录", "No local Codex calls in the last 7 days"],
    ["近 7 天暂无主对话思考 Token 记录", "No main-chat reasoning tokens in the last 7 days"],
    ["Antigravity / 反重力 降智与额度消耗监测台", "Antigravity Degradation & Quota Telemetry"],
    ["核验每轮真实执行模型与思考档位、5h/24h/7d Token 账本与缓存命中率、大上下文「缓存失血」告警（零内容存储）。", "Verify actual execution models & effort tiers, 5h/24h/7d token/USD ledger, cache hit rate & cold-rebill alerts (zero prompt storage)."],
    ["🛡️ 立即监测 Antigravity", "🛡️ Audit Antigravity"],
    ["等待采集 Antigravity 四维诊断指标...", "Waiting for Antigravity 4D diagnostics..."],
    ["正在加载 Antigravity 真实模型与消耗账本...", "Loading Antigravity model & spend ledger..."],
    ["等待读取本机 Antigravity Token 与刀乐账本...", "Waiting for local Antigravity token & USD ledger..."],
    ["等待读取本机 Antigravity 真实模型记录...", "Waiting for local Antigravity model logs..."],
    ["等待自动切分本机 5h 周期消耗小票...", "Waiting for 5h rolling window slices..."],
    ["5h / 24h / 7d / 累计 API 等值刀乐与 Token 账本", "5h / 24h / 7d / All-Time API USD & Token Ledger"],
    ["5h 命中率", "5h Cache Hit"],
    ["主力思考档位", "Primary Effort"],
    ["主模型", "Primary Model"],
    ["主对话", "Main Chat"],
    ["子代理", "Subagent"],
    ["子代理主导", "Subagent-Led"],
    ["🍀 满额刀乐校准 & 防谷歌暗砍监测（支持双点差分）", "🍀 Quota Capacity Calibration & Shrinkage Monitor (2-Point Delta)"],
    ["记录快照后自动按 Δ% 加权推算满额、对比 XHigh vs Medium 费率并监测谷歌是否暗砍额度", "Weighted full-pool estimation from Δ% snapshots, XHigh vs. Medium rate comparison & shrinkage tracking"],
    ["📌 存快照", "📌 Save Snapshot"],
    ["🔍 仅试算", "🔍 Preview Only"],
    ["近期 5h 滚动周期自动切片（扒清每段 Medium vs XHigh 真实构成）", "Recent 5h Rolling Window Slices (Medium vs. XHigh Breakdown)"],
    ["近 7 天分日模型与刀乐拆解（主对话 vs 子代理）", "7-Day Daily Model & USD Breakdown (Main vs. Subagent)"],
    ["区分子代理与主对话，实时捕捉思考档位下降与重启缓存失血重算。", "Separates main chat vs. subagents, catching effort drops & cold cache rebills."],
    ["大上下文「缓存失血」与超长会话提醒", "Large-Context Cold Cache Rebill & Long Session Alerts"],
    ["同对话档位下降 & 429 / 报错", "In-Session Effort Drops & 429 / Errors"],
    ["展开深度明细：每日/每周模型与刀乐账单 · 原始快照管理 · 官方单价表 · 档位/巡检历史", "Show Deep Details: Daily/Weekly Ledger · Raw Snapshots · Official Pricing · History"],
    ["每日 Token 与 API 等值刀乐明细", "Daily Token & API Equivalent USD"],
    ["每周汇总（跨周模型构成与刀乐趋势）", "Weekly Summary (Model Mix & Spend Trend)"],
    ["已记录的云端 % 原始快照（可删错录）", "Recorded Cloud % Snapshots (Deletable)"],
    ["2026 官方 API 计费标准（透明可验）", "2026 Official API Pricing Reference"],
    ["Antigravity 历史巡检记录", "Antigravity Audit History"],
    ["透明归因与防失血说明", "Attribution & Cache Protection Notes"],
    ["运行监测后自动拆解", "Populates after running audit"],
    ["暂无每日账单", "No daily ledger yet"],
    ["暂无周度统计", "No weekly stats yet"],
    ["暂无校准快照", "No calibration snapshots yet"],
    ["暂无 5h 周期切片记录", "No 5h window slices yet"],
    ["暂无 Antigravity 历史记录", "No Antigravity history yet"],
    ["暂无思考档位下降或限流报错", "No effort drops or rate-limit errors"],
    ["暂无缓存失血或超长上下文告警", "No cold cache rebill or long-context alerts"],
    ["近 7 天暂无 Antigravity 模型调用记录", "No Antigravity model calls in the last 7 days"],
    ["0 次缓存失血", "0 Cold Rebills"],
    ["不同思考强度实测费率对照（看 XHigh vs Medium 扣额是否一致）", "Measured Spend Rate by Effort Tier (XHigh vs. Medium)"],
    ["有效校准区间与真实模型×档位小票", "Valid Calibration Intervals & Model × Effort Receipts"],

    // Claude Armor Tab
    ["浏览器待检", "Browser Pending"],
    ["等待手机实测", "Awaiting Mobile Test"],
    ["🔍 体检浏览器", "🔍 Audit Browser"],
    ["⚡ 刷新流", "⚡ Refresh Stream"],
    ["5s 自动刷新", "5s Auto-Refresh"],
    ["等待连接 Clash Verge Mihomo 管道...", "Waiting for Clash Verge Mihomo pipe..."],
    ["等待拉取 Clash Verge 实时连接流...", "Waiting for Clash Verge live connections..."],
    ["展开：Clash Script.js 伴随域覆盖清单 & 本机 node/claude 原生 TCP 连接", "Expand: Clash Script.js Domain Coverage & Native node/claude TCP Sockets"],
    ["Clash Script.js 域名锁死覆盖", "Clash Script.js Domain Pinning"],
    ["本机 claude.exe / node.exe 原生 TCP 连接快照", "Local claude.exe / node.exe Native TCP Snapshot"],
    ["当前无活跃的 claude/node 外联连接", "No active claude/node outbound connections"],
    ["生成二维码中...", "Generating QR code..."],
    ["Clash 局域网代理参数：加载中...", "Clash LAN Proxy Settings: Loading..."],
    ["前 6~8 位数字 (如 424242)", "First 6–8 digits (e.g. 424242)"],
    ["点击右上角「体检浏览器」运行 Chrome 环境体检", "Click \"Audit Browser\" above to run Chrome hygiene checks"],
    ["等待加载 Claude 实际落地出口四库穿透结果...", "Waiting for Claude exit IP 4-DB lookup..."],
    ["Mihomo 未连接", "Mihomo Disconnected"],
    ["管道已直连", "Named Pipe Connected"],
    ["HTTP 已连", "HTTP Connected"],
    ["LAN共享未开", "Allow LAN Off"],
    ["在任意英文项目目录直接输入全局命令", "In any ASCII-path workspace, run global command"],
    ["（或运行项目内", "(or run local script"],
    ["），自动执行 NetPulse 发射前门禁、仅在子进程注入与当前出口 IP 匹配的美国时区 +", ") to run the NetPulse pre-flight gate, inject a matching US timezone in the subprocess +"],
    ["用法更准：同周期记两次剩余 %（如开工先记", "Best accuracy: record remaining % twice in the same cycle (e.g., start at"],
    ["，用一阵再记", ", then later record"],
    ["，无需填分钟）系统自动按两次精确时间戳做", ", no minutes needed) for automatic "],
    ["并拆出 XHigh/Medium 真实构成；也可单次填「剩余 % + 距回血分钟」。", " with XHigh vs. Medium breakdown; or enter Remaining % + Minutes once."],
    ["充值后 72 小时平稳期", "72-Hour Post-Billing Cool-Down"],
    ["备用网页支付隔离", "Web Billing Fallback Isolation"],
    ["与 Claude 绑定同出口。", "pinned to the same Claude exit IP."],
    ["，并始终通过", ", and always launch via"],
    ["：Claude App 单独设 English (US) + 定位「永不」；充值及首 72h 系统地区改美国、时区改西雅图。", ": Set Claude App to English (US) + Location \"Never\"; align region & US timezone during initial 72h."],
    ["：防止弱网自动切国内 5G 或绕过电脑静态住宅代理。", ": Prevents fallback to cellular data or bypassing your static residential proxy."],
    ["：开通后 2~3 天不切 IP、不换设备、不共享账号、不切代理节点。", ": Avoid switching IPs, devices, or nodes for 2–3 days after activation."],
    ["：备份移除 6 月旧", ": Back up and remove legacy"],
    ["：首选语言、HTTP Accept-Language、WebRTC 均已通过。", ": Preferred language, HTTP Accept-Language & WebRTC all passed."],

    // Settings Modal
    ["代理接入与监控策略配置", "Proxy & Monitoring Settings"],
    ["节点备注名称", "Node Display Name"],
    ["例如：美国住宅家宽 / 日本原生节点", "e.g., US-West Residential / Tokyo Native"],
    ["代理接入模式", "Proxy Mode"],
    ["自定义代理端口（HTTP / SOCKS5，推荐对比直连）", "Custom Proxy Port (HTTP/SOCKS5, recommended for direct baseline)"],
    ["跟随 Windows 系统代理", "Follow System Proxy"],
    ["直连 / TUN 虚拟网卡全局模式", "Direct / Global TUN Mode"],
    ["直连 / TUN 全局模式", "Direct / Global TUN Mode"],
    ["代理服务器地址（支持 http:// 或 socks5://）", "Proxy URL (http:// or socks5://)"],
    ["http://127.0.0.1:7897 或 socks5://127.0.0.1:10808", "http://127.0.0.1:7897 or socks5://127.0.0.1:10808"],
    ["使用自定义端口模式时，可同时通过「直连」与「代理」双通道对比 DNS/WebRTC 泄露。", "Custom proxy mode enables simultaneous Direct vs. Proxy comparison for DNS & WebRTC leaks."],
    ["🔍 一键扫描本机代理端口", "🔍 Scan Local Proxy Ports"],
    ["延迟采样周期 (秒)", "Latency Interval (sec)"],
    ["IP 漂移巡检 (秒)", "IP Drift Interval (sec)"],
    ["DNS 泄露巡检 (秒)", "DNS Check Interval (sec)"],
    ["定时测速间隔 (分钟)", "Speedtest Interval (min)"],
    ["定时测速流量档位", "Scheduled Speedtest Preset"],
    ["允许后台巡检", "Background Polling"],
    ["开启后台联网探针定时轮询（延迟/IP/DNS/PoW，默认关闭，本地双端遥测始终每 10s 自动运行）", "Enable background network probe polling (off by default; local dual telemetry always indexes every 10s)"],
    ["开启定时自动带宽测速（默认关闭以节省节点流量）", "Enable scheduled speedtests (off by default to save bandwidth)"],
    ["四大权威 IP 风控库 API Key 配置", "Optional Authoritative IP Risk API Keys"],
    ["1. Scamalytics（免 Key 可直查；API 免费 5,000 次/月）", "1. Scamalytics (Works without key; free API 5,000 req/mo)"],
    ["2. AbuseIPDB API Key（免费 1,000 次/天）", "2. AbuseIPDB API Key (Free 1,000 req/day)"],
    ["3. IPQualityScore (IPQS) API Key（免费 5,000 次/月）", "3. IPQualityScore (IPQS) API Key (Free 5,000 req/mo)"],
    ["4. IPinfo Token（免费 50,000 次/月，解除 429 限流）", "4. IPinfo Token (Free 50,000 req/mo, lifts rate limits)"],
    ["全部提供免费个人额度，密钥仅保存在本机 SQLite 数据库中。", "All offer free tiers; keys are stored locally in SQLite only."],
    ["留空表示不启用或保持原值", "Leave blank to disable or keep existing"],
    ["留空表示使用公开免费接口", "Leave blank to use free public API"],
    ["留空表示不启用", "Leave blank to disable"],
    ["API Key (留空用公开直查)", "API Key (blank = public lookup)"],
    ["Username (可选)", "Username (optional)"],
    ["已配置官方 Key（留空保持不变）", "Official key saved (leave blank to keep)"],
    ["已配置（留空保持不变）", "Saved (leave blank to keep)"],
    ["清除", "Clear"],
    ["清空全部", "Clear All"],
    ["取消", "Cancel"],
    ["保存并生效", "Save & Apply"],
    ["保存并同步", "Save & Sync"],
    ["配置已保存", "Settings saved"],

    // Common Table Headers / Labels / Tags
    ["日期", "Date"],
    ["模型", "Model"],
    ["真实模型（含档位）", "Actual Model (Effort)"],
    ["档位", "Effort"],
    ["档位构成", "Effort Mix"],
    ["角色", "Role"],
    ["轮次", "Turns"],
    ["轮次 / Token", "Turns / Tokens"],
    ["轮次 / 思考", "Turns / Thinking"],
    ["会话 / 调用", "Sessions / Calls"],
    ["Token / 思考", "Tokens / Thinking"],
    ["API 等值 / Token", "API USD / Tokens"],
    ["输入 / 1M", "Input / 1M"],
    ["缓存读 / 1M", "Cache Read / 1M"],
    ["输出 / 1M", "Output / 1M"],
    ["估算哈希", "Est. Hashes"],
    ["失血", "Rebills"],
    ["状态", "Status"],
    ["操作", "Action"],
    ["分类", "Category"],
    ["判定", "Verdict"],
    ["窗口", "Window"],
    ["窗口 / 剩余", "Window / Left"],
    ["剩余 %", "Left %"],
    ["官方 API 等值", "API Equiv USD"],
    ["官方等值", "API Equiv"],
    ["总 Token", "Total Tokens"],
    ["缓存省下", "Cache Saved"],
    ["本地端口", "Local Port"],
    ["进程 (PID)", "Process (PID)"],
    ["远端目标", "Remote Target"],
    ["目标域名 : 端口", "Target Host : Port"],
    ["规则 → 出口", "Rule → Exit"],
    ["命中规则 → 实际出口", "Matched Rule → Exit"],
    ["来源设备 / 进程", "Source Device / Process"],
    ["手机 IP", "Mobile IP"],
    ["初始化", "Init"],
    ["暂无数据", "No data yet"],
    ["暂无历史记录", "No history yet"],
    ["加载中...", "Loading..."],
    ["未启用", "Disabled"],
    ["安全", "Safe"],
    ["正常", "Normal"],
    ["异常", "Alert"],
    ["失败", "Failed"],
    ["超时", "Timeout"],
    ["删除", "Delete"],
    ["自动", "Auto"],
    ["开", "On"],
    ["关", "Off"],
    ["关闭", "Off"],
    ["是", "Yes"],
    ["否", "No"],
    ["开启 ✅", "Enabled ✅"],
    ["已开启 ✅", "Enabled ✅"],
    ["已检测", "Checked"],
    ["已结束", "Ended"],
    ["查询失败", "Lookup Failed"],
    ["获取失败", "Fetch Failed"],
    ["点击选用", "Use"],
    ["点击右上角刷新", "Click refresh above"],
  ]);

  const REGEX_RULES = [
    // Header status line
    [/^直连\s*\/\s*TUN\s*全局模式\s*·\s*双端本地\s*10s\s*自动同步\s*·\s*后台联网探针已关闭（按需运行）$/, "Direct / TUN Mode · Local Dual Sync (10s) · Background Probes Off (On-Demand)"],
    [/^直连\s*\/\s*TUN\s*全局模式\s*·\s*(.+)$/, "Direct / TUN Mode · $1"],
    [/^代理通道\s+([^\s·]+)\s*·\s*(.+)$/, "Proxy $1 · $2"],
    [/^系统代理\s+([^\s·]+)\s*·\s*(.+)$/, "System Proxy $1 · $2"],
    [/双端本地\s*10s\s*自动同步/, "Local Dual Sync (10s)"],
    [/后台联网探针已关闭（按需运行）/, "Background Probes Off (On-Demand)"],
    [/后台联网巡检中/, "Background Probes Active"],

    // Bridge status & countdowns
    [/^数据桥\s*Rev\s*#(\d+)\s*·\s*10s\s*自动同步$/, "Bridge Rev #$1 · 10s Auto-Sync"],
    [/^数据桥离线\s*·\s*Rev\s*#(\d+)$/, "Bridge Offline · Rev #$1"],
    [/^剩余\s*(\d+(?:\.\d+)?)%$/, "$1% Left"],
    [/^(\d+)天\s*(\d{2}:\d{2}:\d{2})\s*后重置$/, "Resets in $1d $2"],
    [/^(\d{2}:\d{2}:\d{2})\s*后重置$/, "Resets in $1"],
    [/^(\d+)天(\d+)小时(\d+)分钟后重置$/, "Resets in $1d $2h $3m"],
    [/^(\d+)小时(\d+)分钟后重置$/, "Resets in $1h $2m"],
    [/^(\d+)分钟后重置$/, "Resets in $1m"],
    [/^燃速采样中\s*(.+)$/, "Sampling burn rate · $1"],
    [/^读数\s*(\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})$/, "Observed $1"],
    [/^更新于\s*(.+)$/, "Updated $1"],
    [/^（最近采样[：:]\s*([^）]+)）$/, "(Last sample: $1)"],
    [/^\(最近采样[：:]\s*([^)]+)\)$/, "(Last sample: $1)"],
    [/^最近采样[：:]\s*(.+)$/, "Last sample: $1"],

    // Verdict headlines & dual monitor dynamic strings
    [/^活动\s+(.+)$/, "Active · $1"],
    [/^正在积累日常对话，已有读数会持续更新，5 小时额度还剩\s*(\d+(?:\.\d+)?)%，每周额度还剩\s*(\d+(?:\.\d+)?)%。$/, "Building daily baseline; 5-hour quota $1% / weekly $2% remaining."],
    [/^正在积累日常对话，已有读数会持续更新，5 小时额度还剩\s*(\d+(?:\.\d+)?)%。$/, "Building daily baseline; 5-hour quota at $1% remaining."],
    [/^正在积累日常对话，已有读数会持续更新，每周额度还剩\s*(\d+(?:\.\d+)?)%。$/, "Building daily baseline; weekly quota at $1% remaining."],
    [/^正在积累日常对话，已有读数会持续更新，额度等待新读数。$/, "Building daily baseline; waiting for fresh quota snapshots."],
    [/^已采样的日常表现平稳，5 小时额度还剩\s*(\d+(?:\.\d+)?)%。$/, "Sampled performance stable; 5-hour quota at $1% remaining."],
    [/^已采样的日常表现平稳，每周额度还剩\s*(\d+(?:\.\d+)?)%。$/, "Sampled performance stable; weekly quota at $1% remaining."],
    [/^当前表现稳定，5 小时额度还剩\s*(\d+(?:\.\d+)?)%。$/, "Performance stable; 5-hour quota at $1% remaining."],
    [/^当前表现稳定，每周额度还剩\s*(\d+(?:\.\d+)?)%。$/, "Performance stable; weekly quota at $1% remaining."],
    [/^还能聊约\s*(\d+)\s*轮$/, "~$1 turns left"],
    [/^(\$[0-9.]+)\s*\/\s*(\$[0-9.]+)\s*·\s*本机新增\s*(\$[0-9.]+)$/, "$1 / $2 · Local +$3"],
    [/^消耗\s*([0-9.]+%)\/小时\s*·\s*(\$[0-9.]+)\/小时$/, "Burn $1/hr · $2/hr"],
    [/^按当前燃速约\s*(\d+)小时(\d+)分耗尽$/, "At current pace, depletes in ~$1h $2m"],
    [/^按当前燃速约\s*(\d+)分钟耗尽$/, "At current pace, depletes in ~$1m"],
    [/^每\s*1%\s*折合\s*(\$[0-9.]+)（历史参考）$/, "~$1 / 1% (historical)"],
    [/^每\s*1%\s*折合\s*(\$[0-9.]+)$/, "~$1 / 1%"],
    [/^每\s*1%\s*约\s*(\$[0-9.]+)$/, "~$1 / 1%"],
    [/^当前\s*(\d+(?:\.\d+)?)\/100\s*·\s*正在积累同档位基线$/, "Latest $1/100 · Building tier baseline"],
    [/^当前\s*(\d+(?:\.\d+)?)\/100\s*·\s*高于基线\s*\+?(\d+(?:\.\d+)?)分$/, "Latest $1/100 · +$2 above baseline"],
    [/^当前\s*(\d+(?:\.\d+)?)\/100\s*·\s*与基线持平$/, "Latest $1/100 · On baseline"],
    [/^当前\s*(\d+(?:\.\d+)?)\/100\s*·\s*略低于基线$/, "Latest $1/100 · Slightly below baseline"],
    [/^👉\s*照常使用，样本充足后会自动判断$/, "👉 Keep using normally — auto-evaluation activates once enough turns accumulate"],
    [/^👉\s*状态健康，可放心正常使用。$/, "👉 Healthy performance — safe to continue normal usage."],
    [/^\$([0-9.]+)\s*\/\s*次$/, "$$$1 / run"],
    [/^本机账本\s*\$([0-9.]+)$/, "Local ledger $$$1"],
    [/^本机账本\s*\$([0-9.]+)\s*·?\s*重置时间待同步$/, "Local ledger $$$1 · Reset pending"],
    [/^防暗砍基线积累中\s*\((\d+)\/(\d+)\s*周期\)$/, "Shrinkage baseline ($1/$2 cycles)"],
    [/^📉\s*防暗砍监测[：:]\s*5h\s*窗口采样积累中\s*\((\d+)\/(\d+)\s*组高置信区间\)$/, "📉 Shrinkage Monitor: 5h window sampling ($1/$2 high-conf intervals)"],
    [/^📉\s*防暗砍监测[：:]\s*每周窗口采样积累中\s*\((\d+)\/(\d+)\s*组高置信区间\)$/, "📉 Shrinkage Monitor: Weekly window sampling ($1/$2 high-conf intervals)"],
    [/^5h\s*窗口采样积累中\s*\((\d+)\/(\d+)\s*组高置信区间\)$/, "5h window sampling ($1/$2 high-conf intervals)"],
    [/^每周窗口采样积累中\s*\((\d+)\/(\d+)\s*组高置信区间\)$/, "Weekly window sampling ($1/$2 high-conf intervals)"],
    [/^满额\s*(\$[0-9.]+)$/, "Full Pool $1"],
    [/^\(每\s*1%\s*≈\s*(\$[0-9.]+)\s*·\s*(\d+\/\d+)\s*组高置信\)$/, "(~$1 / 1% · $2 high-conf)"],
    [/^每\s*1%\s*=\s*(\$[0-9.]+)\s*·\s*累计\s*(\d+(?:\.\d+)?)%\s*\((\d+)\s*组\)$/, "$1 / 1% · $2% total ($3 intervals)"],
    [/^\((\d+)\s*组\)$/, "($1 intervals)"],
    [/^推算单轮\s*5h\s*满额(?:约|高达)\s*(\$[0-9.]+)（约\s*Codex Plus 5h\s*的\s*([0-9.]+×)）.*$/, "Est. 5h full pool: ~$1 (~$2 of Codex Plus 5h)."],
    [/^推算单轮\s*5h\s*满额约\s*(\$[0-9.]+)，与主流\s*Pro\/Plus\s*5h\s*额度相当。$/, "Est. 5h full pool: ~$1 (in line with typical Pro/Plus 5h pools)."],
    [/^推算每周满额约\s*(\$[0-9.]+)，.*$/, "Est. weekly full pool: ~$1."],
    [/^(.+?)\s*\(促销价\)$/, "$1 (Promo)"],
    [/^([A-Za-z0-9_.-]+)\s+(\d+)轮\s+(\$[0-9.]+)\s*\((\d+)%\)$/, "$1 · $2 turns · $3 ($4%)"],
    [/^(5h|周池)\s+(\d+(?:\.\d+)?)%\s*→\s*(\d+(?:\.\d+)?)%\s*·\s*(\d+)\s*轮\s*\(([^)]+)\)\s*·\s*(.+?)\s*主导\s*\((\d+)%\)$/, "$1 $2% → $3% · $4 turns ($5) · $6 led ($7%)"],
    [/^(.+?)\s*主导\s*\((\d+)%\)$/, "$1 led ($2%)"],
    [/^codex-auto-review\s*免费剔除\s*·\s*(\d+)\s*笔$/, "codex-auto-review free excluded · $1 turns"],
    [/^(\$(?:[0-9.]+))\s*·\s*([0-9.]+|待采样)\s*积分$/, "$1 · $2 credits"],
    [/^已排除\s*·\s*权限\s*(\d+)\s*·\s*限流\s*(\d+)\s*·\s*工具不可用\s*(\d+)\s*·\s*用户取消\s*(\d+)$/, "Excluded · Auth $1 · Rate-Limit $2 · Tool N/A $3 · Aborted $4"],
    [/^查看近期\s*(\d+)\s*条原帖（含中英对照）\s*\/\s*粘贴研判$/, "View $1 recent posts (bilingual) / Offline paste check"],
    [/^查看近期\s*(\d+)\s*条原贴（含中英对照）\s*\/\s*粘贴研判$/, "View $1 recent posts (bilingual) / Offline paste check"],
    [/^🟢\s*已官宣重置\s*·\s*(\d+)%$/, "🟢 Reset Confirmed · $1%"],
    [/^🟢\s*极高概率重置\s*·\s*(\d+)%$/, "🟢 High Reset Odds · $1%"],
    [/^🟡\s*疑似重置风向\s*·\s*(\d+)%$/, "🟡 Possible Reset · $1%"],
    [/^⚪\s*暂无重置信号\s*·\s*(\d+)%$/, "⚪ No Reset Signal · $1%"],
    [/^【演示数据】将于明天美西时间日终前，面向所有 Pro\/Plus 席位滚动执行全员周额度重置。$/, "[Demo] Rolling out a global weekly rate-limit reset for Pro/Plus seats tomorrow before EOD PST."],
    [/^【演示数据】伴随今日版本更新，Antigravity 全员额度重置现已正式上线。$/, "[Demo] Quota reset is live for all Antigravity users alongside today's update."],
    [/^原文[：:]\s*(.+)$/, "Original: $1"],
    [/^已于北京时间\s*(.+?)\s*官宣启动重置.*$/, "Official reset announced ($1 UTC+8)"],
    [/^预计北京时间\s*(.+)$/, "Est. $1 (UTC+8)"],

    // IP / DNS / Latency / Overview composite labels
    [/^机房\s*IDC[：:]\s*(是|否)$/, (_, v) => `Datacenter IDC: ${v === "是" ? "Yes" : "No"}`],
    [/^代理\s*Proxy[：:]\s*(是|否)$/, (_, v) => `Proxy: ${v === "是" ? "Yes" : "No"}`],
    [/^VPN[：:]\s*(是|否)$/, (_, v) => `VPN: ${v === "是" ? "Yes" : "No"}`],
    [/^Tor\s*出口[：:]\s*(是|否)$/, (_, v) => `Tor Exit: ${v === "是" ? "Yes" : "No"}`],
    [/^滥用记录[：:]\s*(是|否)$/, (_, v) => `Abuse Record: ${v === "是" ? "Yes" : "No"}`],
    [/^爬虫特征[：:]\s*(是|否)$/, (_, v) => `Bot / Crawler: ${v === "是" ? "Yes" : "No"}`],
    [/^移动网络[：:]\s*(是|否)$/, (_, v) => `Mobile Carrier: ${v === "是" ? "Yes" : "No"}`],
    [/^(\d+)\/(\d+)\s*清白$/, "$1/$2 Clean"],
    [/^(\d+)\/(\d+)\s*命中$/, "$1/$2 Listed"],
    [/^抖动\s*(.+?)\s*·\s*丢包\s*(.+?)\s*·\s*直连\s*(.+)$/, "Jitter $1 · Loss $2 · Direct $3"],
    [/^Jitter\s*(.+?)\s*·\s*Loss\s*(.+?)\s*·\s*直连\s*(.+)$/, "Jitter $1 · Loss $2 · Direct $3"],
    [/^(\d+)\s*次$/, "$1"],
    [/^(\d+)\s*轮$/, "$1 turns"],
    [/^(\d+)\s*条$/, "$1 items"],
    [/^(\d+)\s*台在线$/, "$1 online"],
    [/^([\d.]+)秒$/, "$1s"],
    [/^累计测速流量[：:]\s*(.+)$/, "Total Speedtest Data: $1"],
    [/^24h\s*可用率[：:]\s*(.+)$/, "24h Uptime: $1"],
    [/^代理\s*DNS[：:]\s*(.+)$/, "Proxy DNS: $1"],
    [/^首次\s*(.+?)\s*·\s*抖动\s*(.+)$/, "First $1 · Jitter $2"],
    [/^丢包\s*(\d+(?:\.\d+)?)%\s*·\s*失败\s*(.*)$/, "Loss $1% · Fail $2"],
    [/^抖动\s*(.+?)\s*·\s*丢包\s*(.+)$/, "Jitter $1 · Loss $2"],
    [/^当前[：:]\s*(.+)$/, "Current: $1"],
    [/^默认[：:]\s*(.+)$/, "Default: $1"],
    [/^(\d+)\s*\/\s*(\d+)\s*已确认$/, "$1 / $2 confirmed"],
    [/^(\d+)%\s*正常$/, "$1% OK"],
    [/^([\d.]+)s\s*平均$/, "$1s avg"],
    [/^(\d+)%\s*通过$/, "$1% pass"],
  ];

  // Fallback inline phrase replacements when composite strings mix EN + ZH
  const PARTIAL_RULES = [
    [/直连\s+/g, "Direct "],
    [/代理\s+/g, "Proxy "],
    [/清白/g, "Clean"],
    [/待采样/g, "Pending"],
    [/待校准/g, "Uncalibrated"],
    [/待配置\s*Key/g, "Key Needed"],
    [/未配置\s*API\s*Key/g, "API Key Not Set"],
    [/配置\s*API\s*Key/g, "Set API Key"],
    [/去填\s*Key/g, "Add Key"],
    [/去填\s*Token/g, "Add Token"],
    [/免费申请/g, "Get Free Key"],
    [/暂不可用/g, "Unavailable"],
    [/仅\s*IPv4/g, "IPv4 Only"],
    [/未启用/g, "Disabled"],
    [/无反向解析记录/g, "No reverse DNS record"],
    [/（历史参考）/g, " (historical)"],
    [/节点稳定/g, "Stable"],
    [/稳定度/g, "Stability"],
    [/尚未检测/g, "Not Checked"],
    [/本机新增\s*/g, "Local +"],
    [/后重置/g, "to reset"],
    [/周池/g, "Weekly"],
    [/满额/g, "Full Pool"],
    [/主导/g, "led"],
    [/\(促销价\)/g, "(Promo)"],
    [/（促销价）/g, "(Promo)"],
    [/(\d+)\s*轮/g, "$1 turns"],
    [/(\d+)\s*组高置信/g, "$1 high-conf"],
    [/(\d+)\s*组/g, "$1 intervals"],
    [/累计\s*/g, "Total "],
    [/每\s*1%/g, "Per 1%"],
  ];

  const origTextMap = new WeakMap();
  const SKIP_TAGS = new Set(["SCRIPT", "STYLE", "NOSCRIPT", "CODE", "PRE"]);
  let activeLang = "zh";
  let applying = false;
  let scheduled = false;

  function detectInitialLang() {
    try {
      const params = new URLSearchParams(window.location.search);
      const q = (params.get("lang") || "").toLowerCase();
      if (q === "en" || q === "zh") return q;
    } catch (err) {
      console.warn("i18n query parse skipped:", err);
    }
    try {
      const saved = (localStorage.getItem(STORAGE_KEY) || "").toLowerCase();
      if (saved === "en" || saved === "zh") return saved;
    } catch (err) {
      console.warn("i18n storage read skipped:", err);
    }
    const navLang = (navigator.language || navigator.userLanguage || "en").toLowerCase();
    return navLang.startsWith("zh") ? "zh" : "en";
  }

  function translateString(raw) {
    if (!raw || typeof raw !== "string") return raw;
    if (!/[\u4e00-\u9fff]/.test(raw)) return raw;

    const lead = raw.match(/^\s*/)[0];
    const trail = raw.match(/\s*$/)[0];
    const core = raw.slice(lead.length, raw.length - trail.length);
    if (!core) return raw;

    if (EXACT_MAP.has(core)) {
      return lead + EXACT_MAP.get(core) + trail;
    }

    let out = core;
    for (const [re, rep] of REGEX_RULES) {
      if (re.test(out)) {
        out = out.replace(re, rep);
        if (!/[\u4e00-\u9fff]/.test(out)) {
          return lead + out + trail;
        }
      }
    }

    if (EXACT_MAP.has(out.trim())) {
      return lead + EXACT_MAP.get(out.trim()) + trail;
    }

    // Fallback inline replacement for composite dynamic badges/strings
    for (const [re, rep] of PARTIAL_RULES) {
      out = out.replace(re, rep);
    }
    return lead + out + trail;
  }

  function shouldSkipElement(el) {
    if (!el || el.nodeType !== Node.ELEMENT_NODE) return false;
    if (SKIP_TAGS.has(el.tagName)) return true;
    if (el.id === "btnToggleLang" || el.hasAttribute("data-no-i18n")) return true;
    return false;
  }

  function applyAttributes(el, lang) {
    const attrs = ["placeholder", "title", "aria-label"];
    for (const attr of attrs) {
      if (!el.hasAttribute(attr)) continue;
      const key = "i18nOrig" + attr.replace(/(^|-)([a-z])/g, (_, _p, c) => c.toUpperCase());
      const cur = el.getAttribute(attr) || "";
      if (!el.dataset[key] || (lang === "en" && /[\u4e00-\u9fff]/.test(cur))) {
        el.dataset[key] = cur;
      }
      const orig = el.dataset[key];
      const next = lang === "en" ? translateString(orig) : orig;
      if (next !== cur) {
        el.setAttribute(attr, next);
      }
    }
  }

  function applyToTree(root) {
    if (!root) return;
    applying = true;
    try {
      const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT | NodeFilter.SHOW_ELEMENT, {
        acceptNode(node) {
          if (node.nodeType === Node.ELEMENT_NODE) {
            return shouldSkipElement(node) ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT;
          }
          if (node.parentElement && shouldSkipElement(node.parentElement)) {
            return NodeFilter.FILTER_REJECT;
          }
          return NodeFilter.FILTER_ACCEPT;
        },
      });

      let node = walker.currentNode;
      while (node) {
        if (node.nodeType === Node.ELEMENT_NODE) {
          applyAttributes(node, activeLang);
        } else if (node.nodeType === Node.TEXT_NODE) {
          const cur = node.nodeValue || "";
          if (cur.trim()) {
            const hasCjk = /[\u4e00-\u9fff]/.test(cur);
            if (!origTextMap.has(node) || hasCjk) {
              origTextMap.set(node, cur);
            }
            const orig = origTextMap.get(node);
            const next = activeLang === "en" ? translateString(orig) : orig;
            if (next !== cur) {
              node.nodeValue = next;
            }
          }
        }
        node = walker.nextNode();
      }
    } finally {
      applying = false;
    }
  }

  function updateToggleButton() {
    const btn = document.getElementById("btnToggleLang");
    if (!btn) return;
    btn.textContent = activeLang === "en" ? "🌐 中文" : "🌐 EN";
    btn.title = activeLang === "en" ? "切换到中文界面" : "Switch to English UI";
  }

  function applyLanguage(lang, persist = false) {
    activeLang = lang === "en" ? "en" : "zh";
    if (persist) {
      try {
        localStorage.setItem(STORAGE_KEY, activeLang);
      } catch (err) {
        console.warn("i18n storage write skipped:", err);
      }
    }
    document.documentElement.lang = activeLang === "en" ? "en" : "zh-CN";
    document.title = activeLang === "en" ? TITLE_EN : TITLE_ZH;
    updateToggleButton();
    applyToTree(document.body);
  }

  function scheduleApply() {
    if (scheduled || applying) return;
    scheduled = true;
    requestAnimationFrame(() => {
      scheduled = false;
      if (activeLang === "en") {
        applyToTree(document.body);
      }
      updateToggleButton();
    });
  }

  function init() {
    activeLang = detectInitialLang();
    const btn = document.getElementById("btnToggleLang");
    if (btn) {
      btn.addEventListener("click", () => {
        applyLanguage(activeLang === "en" ? "zh" : "en", true);
      });
    }

    const observer = new MutationObserver((mutations) => {
      if (applying || activeLang !== "en") return;
      for (const m of mutations) {
        if (m.type === "childList" && m.addedNodes.length > 0) {
          scheduleApply();
          return;
        }
        if (m.type === "characterData" && /[\u4e00-\u9fff]/.test(m.target.nodeValue || "")) {
          scheduleApply();
          return;
        }
      }
    });

    observer.observe(document.body, {
      childList: true,
      subtree: true,
      characterData: true,
    });

    applyLanguage(activeLang, false);
  }

  window.NetPulseI18n = {
    getLang: () => activeLang,
    setLang: (lang) => applyLanguage(lang, true),
    toggleLang: () => applyLanguage(activeLang === "en" ? "zh" : "en", true),
    apply: () => applyToTree(document.body),
    translateString,
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
