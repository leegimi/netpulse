/* NetPulse Interactive Dashboard Frontend (Zero External CDN Dependencies) */

const state = {
  config: null,
  overview: null,
  dualSummary: null,
  dualCalibrationRevision: null,
  dualCalibrationSnapshot: 0,
  canaryPending: new Set(),
  canaryRunning: { codex: false, antigravity: false },
  canaryFinished: {},
  canaryVersion: 0,
  historyHours: 24,
  latencyPoints: [],
  speedPreset: "standard",
  webrtcResult: null,
  sse: null,
  radarTimer: null,
};

const $ = (id) => document.getElementById(id);

function esc(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function fmtTime(iso, withDate = false) {
  if (!iso) return "--";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  const pad = (n) => String(n).padStart(2, "0");
  const t = `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  if (!withDate) return t;
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${t}`;
}

function fmtBytes(bytes) {
  if (!bytes || bytes <= 0) return "0 MB";
  const mb = bytes / (1024 * 1024);
  if (mb >= 1024) return `${(mb / 1024).toFixed(2)} GB`;
  return `${mb.toFixed(1)} MB`;
}

function showToast(msg, tone = "info") {
  const wrap = $("toastContainer");
  const el = document.createElement("div");
  el.className = `toast ${tone}`;
  el.textContent = msg;
  wrap.appendChild(el);
  setTimeout(() => el.remove(), 3800);
}

async function api(path, options = {}) {
  const resp = await fetch(path, {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  if (!resp.ok) {
    throw new Error(`HTTP ${resp.status}`);
  }
  return resp.json();
}

/* ==================== Renderers ==================== */

const dualQuotaSources = {
  codex_rate_limits: "Codex 官方读数",
  codex_app_server: "Codex 官方实时读数",
  local_plus_cloud_anchor: "本机增量 + 云端锚点",
  cloud_anchor: "云端锚点",
  uncalibrated: "待校准",
  unobserved: "待读取",
};

const dualQuotaConfidence = {
  observed: "已观测",
  estimated: "估算",
  anchor_only: "仅锚点",
  stale: "读数已过期",
  missing: "待采样",
};

function dualTone(tone) {
  return ["good", "warn", "bad", "info"].includes(tone) ? tone : "info";
}

function dualPercent(value) {
  return typeof value === "number" && Number.isFinite(value) ? `${Number(value.toFixed(1))}%` : "待采样";
}

function dualMoney(value) {
  if (typeof value !== "number" || !Number.isFinite(value)) return "待校准";
  return `$${value.toFixed(value > 0 && value < 0.01 ? 4 : 2)}`;
}

function renderDualWindow(label, window, isAgy) {
  const used = isAgy ? window.estimated_used_pct : window.used_pct;
  const remaining = isAgy ? window.estimated_remaining_pct : window.remaining_pct;
  const resetAt = Date.parse(window.resets_at_iso ?? "");
  const resetLabel = isAgy ? window.reset_countdown_label : window.remaining_label;
  const observed = window.anchor_at || window.observed_at;
  const stale = window.confidence === "stale";
  const known = typeof used === "number" && Number.isFinite(used);
  const fill = known && !stale ? Math.min(100, Math.max(0, used)) : 0;
  const tone = stale ? "" : fill >= 95 ? "at-limit" : fill >= 80 ? "near-limit" : "";
  const source = dualQuotaSources[window.source] || "待读取";
  const confidence = dualQuotaConfidence[window.confidence] || "待采样";
  const money = window.estimated_used_usd == null
    ? `本机账本 ${dualMoney(window.window_usage?.api_usd)}`
    : `${dualMoney(window.estimated_used_usd)} / ${dualMoney(window.full_pool_usd)} · 本机新增 ${dualMoney(window.post_anchor_usd)}`;
  const burn = Number.isFinite(window.burn_pct_per_hour)
    ? `消耗 ${dualPercent(window.burn_pct_per_hour)}/小时 · ${dualMoney(window.burn_usd_per_hour)}/小时`
    : "";
  const turns = stale
    ? "点击「同步剩余 %」读取当前周期"
    : window.estimated_turns_left == null ? "轮次待估" : `还能聊约 ${window.estimated_turns_left} 轮`;
  const value = Number.isFinite(window.usd_per_pct) ? `每 1% 折合 ${dualMoney(window.usd_per_pct)}` : "每 1% 待校准";
  const shrink = window.shrinkage;
  return `
    <div class="dual-window ${tone} ${stale ? "is-stale" : ""}">
      <div class="dual-quota-top">
        <strong>${esc(label)}</strong>
        <span class="dual-percent mono">${stale ? "上周期已过期 · 请同步" : known ? `剩余 ${dualPercent(remaining)}` : "额度待同步"}</span>
      </div>
      ${known ? `<div class="dual-progress" role="progressbar" aria-label="${esc(label)}已用额度"
        aria-valuemin="0" aria-valuemax="100" aria-valuenow="${fill}"
        style="--dual-used: ${fill / 100}"><span></span></div>` : ""}
      <div class="dual-quota-details">
        ${isAgy ? `<strong>${esc(turns)}</strong><span class="mono">${esc(money)}</span>`
          : `<strong>${esc(window.eta_label || "燃速采样中")}</strong>${burn ? `<span class="mono">${esc(burn)}</span>` : ""}`}
        <span class="mono" ${Number.isFinite(resetAt) ? `data-dual-reset="${resetAt}"` : ""}>${esc(resetLabel || "重置时间待同步")}</span>
      </div>
      <div class="dual-quota-details">
        <span class="mono">${esc(value)}${window.calibration_source === "historical_cycle" ? "（历史参考）" : ""}</span>
        ${shrink ? `<span class="badge ${dualTone(shrink.tone)}">${esc(shrink.label)}</span>` : ""}
      </div>
      <div class="dual-quota-details">
        <span class="tag">${esc(source)}</span><span class="tag">${esc(confidence)}</span>
        ${observed ? `<span>读数 ${esc(fmtTime(observed, true))}</span>` : ""}
      </div>
    </div>
  `;
}

function renderDualLedger(windows, isAgy) {
  const periods = [["5h", "近 5h"], ["7d", "近 7 天"], ["all", "累计"]];
  if (isAgy) periods.splice(1, 0, ["24h", "近 24h"]);
  return `<dl class="dual-ledger ${isAgy ? "dual-ledger-agy" : ""}">${periods.map(([key, label]) => {
    const usage = windows[key] || {};
    const credits = Number.isFinite(usage.codex_credits) ? Number(usage.codex_credits.toFixed(4)) : "待采样";
    return `<div><dt>${label}</dt><dd class="mono">${dualMoney(usage.api_usd)}${isAgy ? "" : ` · ${credits} 积分`}</dd></div>`;
  }).join("")}</dl>`;
}

function updateDualCountdowns() {
  const now = Date.now();
  document.querySelectorAll("[data-dual-reset]").forEach((element) => {
    const seconds = Math.ceil((Number(element.dataset.dualReset) - now) / 1000);
    if (seconds <= 0) {
      element.textContent = "已到重置时间 · 等待新读数";
      element.closest(".dual-window")?.classList.add("is-stale");
      return;
    }
    const hours = Math.floor(seconds / 3600);
    const mins = Math.floor(seconds % 3600 / 60);
    const secs = seconds % 60;
    const clock = [hours % 24, mins, secs].map((part) => String(part).padStart(2, "0")).join(":");
    element.textContent = `${hours >= 24 ? `${Math.floor(hours / 24)}天 ${clock}` : clock} 后重置`;
  });
}

function renderDualBehavior(view, [verdictId, badgeId, behaviorId, expertId]) {
  const verdict = view.verdict || {};
  const passive = view.passive || {};
  const tone = dualTone(verdict.tone);
  const banner = $(verdictId);
  const badge = $(badgeId);
  banner.className = `dual-verdict ${tone}`;
  badge.className = `badge ${tone}`;
  const headline = banner.querySelector(".dual-verdict-headline");
  const action = banner.querySelector(".dual-verdict-action");
  const actionText = verdict.action_hint ? `👉 ${verdict.action_hint}` : "";
  if (verdict.badge && badge.textContent !== verdict.badge) badge.textContent = verdict.badge;
  if (verdict.headline && headline.textContent !== verdict.headline) headline.textContent = verdict.headline;
  if (action.textContent !== actionText) action.textContent = actionText;

  const signals = passive.signals || [];
  $(behaviorId).innerHTML = signals.map((signal) => `
    <li class="dual-behavior-pill ${dualTone(signal.tone)}">
      <span>${esc(signal.label)}</span><strong>${esc(signal.short_value)}</strong>
    </li>`).join("");

  const excluded = passive.excluded_counts || {};
  const exclusions = `已排除 · 权限 ${excluded.permission_denied ?? 0} · 限流 ${excluded.rate_limited ?? 0}
    · 工具不可用 ${excluded.tool_unavailable ?? 0} · 用户取消 ${excluded.user_aborted ?? 0}`;
  const comparable = passive.difficulty_matched ? "已按上下文规模匹配基线" : "匹配样本不足时参考同模型档位整体基线";
  const formatScore = (value) => Number.isFinite(value) ? value.toFixed(2) : "待采样";
  $(expertId).innerHTML = `<p>${esc(verdict.expert_summary || passive.expert_summary || "等待本机行为样本")}</p>
    <p>${esc(exclusions)} · ${esc(comparable)}</p>
    <ul>${signals.map((signal) => `<li>${esc(signal.label)} · 覆盖率 ${dualPercent(signal.coverage_pct)}
      · MAD z ${formatScore(signal.latest_z)} · EWMA ${formatScore(signal.latest_ewma)}</li>`).join("")}</ul>`;
}

const dualCanaryProviders = ["codex", "antigravity"];
const dualCanaryControls = {
  codex: {
    run: "btnDualCodexCanary",
    calibration: [["btnDualCodexCalibXHigh", "xhigh", "XHigh"], ["btnDualCodexCalibMed", "medium", "Medium"],
      ["btnDualCodexCalibLow", "low", "Low"]],
  },
  antigravity: {
    run: "btnDualAgyCanary",
    calibration: [["btnDualAgyCalibXHigh", "xhigh", "XHigh"], ["btnDualAgyCalibMed", "medium", "Medium"],
      ["btnDualAgyCalibLow", "low", "Low"]],
  },
};
const dualCanaryTasks = [
  ["t1", "边界算法"], ["t2", "多约束推演"], ["t3", "找 Bug 补丁"], ["t4", "状态机追踪"], ["t5", "严遵规则"],
];

function formatCanaryCost(value) {
  return Number.isFinite(value) ? `$${value.toFixed(3)}` : "";
}

function renderDualCanary(canary) {
  const result = canary || {};
  const scores = new Map((result.tasks || []).map((task) => [task.id, task.score]));
  const cost = formatCanaryCost(result.api_usd);
  const score = Number.isFinite(result.latest_score) ? `${result.latest_score} / 100` : "未测";
  const dots = dualCanaryTasks.map(([id, label]) => {
    const points = scores.get(id);
    const dotTone = !Number.isFinite(points) ? "info" : points >= 16 ? "good" : points >= 8 ? "warn" : "bad";
    return `<li class="dual-canary-dot dot-${dotTone}"><span>${esc(label)}</span>
      <strong>${Number.isFinite(points) ? `${points}/20` : "待测"}</strong></li>`;
  }).join("");
  return `<div class="dual-canary-head"><strong>🧪 5 题盲考实测</strong>
      <span class="badge dual-canary-score ${dualTone(result.tone)}">${esc(score)}</span>
      ${cost ? `<span class="dual-meta mono">${esc(cost)} / 次</span>` : ""}
    </div>
    <p class="dual-canary-headline">${esc(result.headline || "点击「考它 5 题」开始")}</p>
    <ul class="dual-canary-dots" aria-label="五项盲考结果">${dots}</ul>
    ${result.cli_available === false && result.cli_hint
      ? `<small class="dual-canary-cli">${esc(result.cli_hint)}</small>` : ""}`;
}

function renderCanaryCalibration(provider, anchors = {}) {
  for (const [id, effort, label] of dualCanaryControls[provider].calibration) {
    const button = $(id);
    const score = anchors[effort];
    button.textContent = Number.isFinite(score) ? `${label} · ${score}/100` : `校准 ${label}`;
  }
}

function updateCanaryButtons(flags) {
  const busy = {};
  for (const provider of dualCanaryProviders) {
    const flag = flags?.[`canary_${provider}`];
    if (typeof flag === "boolean") state.canaryRunning[provider] = flag;
    busy[provider] = state.canaryRunning[provider] || state.canaryPending.has(provider);
    const controls = dualCanaryControls[provider];
    const button = $(controls.run);
    button.disabled = busy[provider];
    button.textContent = busy[provider] ? "盲考中…" : "🧪 考它 5 题";
    button.setAttribute("aria-busy", String(busy[provider]));
    for (const [id] of controls.calibration) $(id).disabled = busy[provider];
  }
  const both = $("btnDualBothCanary");
  both.disabled = busy.codex || busy.antigravity;
  both.setAttribute("aria-busy", String(both.disabled));
}

async function refreshCanaryStatus() {
  const version = state.canaryVersion;
  try {
    const status = await api("/api/dual-monitor/canary-runs?limit=1");
    if (state.canaryVersion === version) updateCanaryButtons(status.running);
  } catch (err) {
    console.warn("盲考状态刷新失败", err.message);
  }
}

async function triggerDualCanary(provider, opts = {}) {
  const providers = provider === "both" ? dualCanaryProviders : [provider];
  if (providers.some((name) => state.canaryRunning[name] || state.canaryPending.has(name))) return;
  for (const name of providers) state.canaryPending.add(name);
  updateCanaryButtons();
  try {
    const response = await fetch("/api/dual-monitor/canary-runs", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ provider, ...opts }),
    });
    if (response.status === 409) {
      showToast("该平台正在盲考，请等待本轮完成", "warn");
      refreshCanaryStatus();
    } else if (response.status === 429) {
      const data = await response.json();
      showToast(`盲考冷却中 · 约 ${data.retry_after_sec} 秒后可再试`, "warn");
    } else if (response.status === 202) {
      const accepted = await response.json();
      let started = false;
      for (const name of providers) {
        if (state.canaryFinished[name] !== accepted.batch_id) {
          state.canaryRunning[name] = true;
          started = true;
        }
      }
      if (started) {
        showToast(
          opts.run_kind === "calibration"
            ? "档位校准已开始（XHigh 深度推理约需 1–3 分钟）"
            : "盲考已开始（XHigh 深度推理约需 1–3 分钟）",
          "info",
        );
      }
    } else {
      showToast("盲考暂时无法启动，请检查模型和档位", "bad");
    }
  } catch (err) {
    showToast("盲考请求失败，请检查本地连接", "bad");
    refreshCanaryStatus();
  } finally {
    for (const name of providers) state.canaryPending.delete(name);
    updateCanaryButtons();
  }
}

function handleCanaryUpdate(update) {
  const provider = update.provider;
  if (!dualCanaryProviders.includes(provider)) return;
  state.canaryVersion += 1;
  state.canaryRunning[provider] = update.status === "running";
  if (update.status === "running") {
    updateCanaryButtons();
    return;
  }
  state.canaryFinished[provider] = update.batch_id;
  updateCanaryButtons();
  const name = provider === "codex" ? "Codex" : "Antigravity";
  const run = update.run || {};
  const cost = formatCanaryCost(run.api_usd);
  if (update.status === "completed") {
    const label = run.run_kind === "calibration" ? "档位校准" : "盲考";
    const over = run.budget_exceeded ? " · 已超提醒线，成绩照常保留" : "";
    showToast(`${name} ${label} ${run.total_score}/100 · ${cost}${over}`, run.budget_exceeded ? "warn" : "good");
    return;
  }
  const messages = {
    cli_unavailable: "找不到可运行的独立 CLI",
    budget_blocked: "预计费用超出预算或该模型费率未知",
    budget_exceeded: `实际消耗 ${cost} · 超出单次预算`,
    timeout: "本轮超时（已达 420s 上限）",
    cli_failed: "CLI 执行失败",
    usage_unavailable: "CLI 未提供用量",
    invalid_response: "输出格式或长度超出要求",
    cancelled: "本轮已取消",
  };
  showToast(`${name} · ${messages[update.status] || "本轮未完成"}`, "warn");
}

function safeExternalUrl(url) {
  return typeof url === "string" && /^https?:\/\//i.test(url.trim()) ? url.trim() : "";
}

function renderSingleResetSignal(provider, report) {
  const item = report || {};
  const handles = (item.handles || []).map((h) => `@${h}`).join(" / ") || (provider === "codex" ? "@thsottiaux" : "@_mohansolo");
  const badgeTone = dualTone(item.tone);
  const badgeText = item.badge || "⚪ 待查询";
  const checked = item.checked_at ? `更新于 ${fmtTime(item.checked_at, true)}` : "尚未抓取";
  const reasons = (item.reasons || []).map((r) => `<span class="tag">${esc(r)}</span>`).join("");
  const timingClass = ["exact", "relative", "eod_window", "day_window"].includes(item.timing_kind)
    ? "is-upcoming"
    : item.timing_kind === "executed" ? "is-executed" : "";
  const timingHtml = item.reset_time_label
    ? `<div class="dual-reset-timing ${timingClass}">⏰ ${esc(item.reset_time_label)}</div>`
    : "";
  const topOrigHtml = item.top_post?.text_zh && item.top_post?.text
    ? `<p class="dual-reset-orig">原文：${esc(item.top_post.text)}</p>`
    : "";
  const warnHtml = item.refresh_warning
    ? `<p class="dual-reset-warn">⚠️ ${esc(item.refresh_warning)}</p>`
    : "";
  const posts = (item.posts || []).map((post) => {
    const href = safeExternalUrl(post.link);
    const pTone = post.probability_pct === 100 || post.probability_pct >= 60 ? "good" : post.probability_pct >= 25 ? "warn" : "info";
    const mainText = post.text_zh || post.text || "";
    const subOrig = post.text_zh && post.text ? `<p class="dual-reset-orig">原文：${esc(post.text)}</p>` : "";
    const timeTag = post.reset_time_label && post.timing_kind && !["unknown", "denied"].includes(post.timing_kind)
      ? `<p class="dual-reset-orig">⏰ ${esc(post.reset_time_label)}</p>`
      : "";
    return `<li class="dual-reset-item">
      <div class="dual-reset-item-head">
        <span>${esc(post.is_original ? "原帖" : "转帖")} · @${esc(post.handle)} · ${esc(post.age_label || "")}</span>
        <span>
          <span class="badge ${pTone}">${esc(String(post.probability_pct))}%</span>
          ${href ? `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer">原文 ↗</a>` : ""}
        </span>
      </div>
      <p class="dual-reset-item-text">${esc(mainText)}</p>
      ${subOrig}
      ${timeTag}
    </li>`;
  }).join("");
  const topLink = safeExternalUrl(item.top_post?.link);
  return `<div class="dual-reset-head">
      <div class="dual-reset-title">
        <strong>📡 官宣重置风向</strong>
        <span class="dual-meta mono">${esc(handles)}</span>
        <span class="badge ${badgeTone}">${esc(badgeText)}</span>
      </div>
      <div class="dual-reset-title">
        <span class="dual-meta">${esc(checked)}</span>
        ${topLink ? `<a class="dual-meta" href="${esc(topLink)}" target="_blank" rel="noopener noreferrer">原帖 ↗</a>` : ""}
        <button class="btn btn-sm btn-ghost" type="button" data-reset-refresh="${esc(provider)}">重抓</button>
      </div>
    </div>
    ${timingHtml}
    <p class="dual-reset-headline">${esc(item.headline || "点击「📡 查重置风向」拉取负责人最新动态。")}</p>
    ${topOrigHtml}
    ${warnHtml}
    ${reasons ? `<div class="dual-reset-reasons">${reasons}</div>` : ""}
    <details class="dual-reset-details">
      <summary>查看近期 ${item.posts?.length || 0} 条原帖（含中英对照）/ 粘贴研判</summary>
      ${posts ? `<ul class="dual-reset-list">${posts}</ul>` : `<p class="dual-meta" style="margin-top:6px;">暂无已抓贴文，可点上方「重抓」或在下方粘贴原帖文本研判。</p>`}
      <form class="dual-reset-paste" data-reset-paste-form="${esc(provider)}">
        <textarea class="input" rows="2" maxlength="2000" placeholder="备用：粘贴 X 贴文内容（例如 Global reset tomorrow around 4pm PST），零联网即时算概率与北京时间"></textarea>
        <div class="dual-reset-paste-row">
          <span class="dual-meta">纯本地规则研判 · 0 Token 消耗</span>
          <button class="btn btn-sm btn-secondary" type="submit">即时研判</button>
        </div>
      </form>
    </details>`;
}

function renderResetSignals(payload) {
  const providers = payload?.providers || {};
  $("dualAgyResetBox").innerHTML = renderSingleResetSignal("antigravity", providers.antigravity);
  $("dualCodexResetBox").innerHTML = renderSingleResetSignal("codex", providers.codex);
}

async function refreshResetSignals(provider = "both", force = false) {
  const btn = $("btnDualResetSignals");
  if (btn) {
    btn.disabled = true;
    btn.textContent = "📡 抓取中…";
  }
  try {
    const res = await api("/api/dual-monitor/reset-signals/refresh", {
      method: "POST",
      body: JSON.stringify({ provider, force }),
    });
    renderResetSignals(res);
    const agy = res.providers?.antigravity;
    const codex = res.providers?.codex;
    const summary = [
      agy && Number.isFinite(agy.probability_pct) ? `反重力 ${agy.probability_pct}%` : null,
      codex && Number.isFinite(codex.probability_pct) ? `Codex ${codex.probability_pct}%` : null,
    ].filter(Boolean).join(" · ");
    const cacheHint = res.cached ? `（命中 10 分钟缓存，点卡片「重抓」可强制刷新）` : "";
    showToast(`重置风向已更新${summary ? `：${summary}` : ""}${cacheHint}`, "good");
  } catch (err) {
    showToast(`重置风向抓取失败: ${err.message}`, "bad");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "📡 查重置风向";
    }
  }
}

async function submitResetPaste(provider, textarea) {
  const text = (textarea?.value || "").trim();
  if (text.length < 2) {
    showToast("请先粘贴要研判的贴文内容", "warn");
    return;
  }
  try {
    const res = await api("/api/dual-monitor/reset-signals/analyze-text", {
      method: "POST",
      body: JSON.stringify({ provider, text }),
    });
    renderResetSignals(res);
    const report = res.providers?.[provider];
    showToast(`本地研判完成：重置概率 ${report?.probability_pct ?? "--"}%`, report?.probability_pct >= 60 ? "good" : "info");
  } catch (err) {
    showToast(`本地研判失败: ${err.message}`, "bad");
  }
}

function renderDualMonitor(summary) {
  if (!Number.isInteger(summary?.revision) || summary.revision < (state.dualSummary?.revision ?? 0)) return false;
  state.dualSummary = summary;
  const badge = $("dualBridgeRevBadge");
  badge.textContent = `数据桥 Rev #${summary.revision} · ${summary.sync_interval_sec}s 自动同步`;
  badge.title = `最近发布 ${fmtTime(summary.generated_at, true)}`;
  badge.className = "badge good";

  const agy = summary.antigravity || {};
  const codex = summary.codex || {};
  const agyCog = agy.cognition || {};
  const codexCog = codex.cognition || {};
  renderDualBehavior(agy, ["dualAgyVerdict", "dualAgyCogBadge", "dualAgyBehavior", "dualAgyExpert"]);
  renderDualBehavior(codex, ["dualCodexVerdict", "dualCodexCogBadge", "dualCodexBehavior", "dualCodexExpert"]);
  $("dualAgyCanaryBox").innerHTML = renderDualCanary(agy.canary);
  $("dualCodexCanaryBox").innerHTML = renderDualCanary(codex.canary);
  renderCanaryCalibration("antigravity", agy.canary?.tier_anchors);
  renderCanaryCalibration("codex", codex.canary?.tier_anchors);
  const agyActive = agy.passive?.model ? agy.passive : agyCog;
  $("dualAgyModelLine").textContent = [agyActive.model, agyActive.effort].filter(Boolean).join(" · ") || "等待本机模型记录";
  $("dualAgyCogMeta").textContent =
    `思考触发 ${dualPercent(agyCog.thinking_pct)} · 档位回落 ${agyCog.tier_drops ?? 0} · 限额报错 ${agyCog.quota_errors ?? 0}`;
  const codexActive = codex.passive?.model ? codex.passive : codexCog;
  const active = [codexActive.model, codexActive.effort].filter(Boolean).join(" · ");
  const configured = [codex.configured_model, codex.configured_effort].filter(Boolean).join(" · ");
  $("dualCodexModelLine").textContent = [active && `活动 ${active}`, configured && `默认 ${configured}`]
    .filter(Boolean).join(" / ") || "等待本机模型记录";
  $("dualCodexCogMeta").textContent =
    `推理占比 ${dualPercent(codexCog.reasoning_pct)} · 重路由 ${codexCog.reroutes ?? 0} · 429/限流 ${codexCog.http_429_count ?? 0}`;
  const periods = [["5h", "5 小时额度"], ["weekly", "每周额度"]];
  $("dualAgyQuotaBox").innerHTML = periods.map(([key, label]) => renderDualWindow(label, agy.quota?.[key] || {}, true)).join("")
    + '<div class="dual-meta">本机消耗 · API 等值</div>'
    + renderDualLedger(agy.windows || {}, true);
  const all = codex.windows?.all || {};
  $("dualCodexQuotaBox").innerHTML = periods.map(([key, label]) => renderDualWindow(label, codex.quota?.[key] || {}, false)).join("")
    + '<div class="dual-meta">本机消耗 · API 等值与 Codex 积分</div>'
    + renderDualLedger(codex.windows || {}, false)
    + `<div class="dual-quota-details"><span class="tag">codex-auto-review 免费剔除 · ${esc(all.free_review_turns ?? 0)} 笔</span>
      ${all.unpriced_turns ? `<span>待定价 ${esc(all.unpriced_turns)} 笔</span>` : ""}</div>`;
  updateDualCountdowns();
  return true;
}

function renderHeader(cfg, status) {
  if (!cfg) return;
  $("nodeNameBadge").textContent = cfg.node_name || "我的主力节点";
  const modeLabel =
    cfg.proxy_mode === "custom"
      ? `自定义代理: ${cfg.effective_proxy_url || "未填写"}`
      : cfg.proxy_mode === "system"
      ? `系统代理: ${cfg.effective_proxy_url || "自动/直连"}`
      : "直连 / TUN 全局模式";
  const networkStatus = cfg.auto_monitor_enabled && cfg.background_network_probes_enabled
    ? "后台联网巡检中"
    : "后台联网探针已关闭（按需运行）";
  $("proxyStatusLine").textContent = `${modeLabel} · 双端本地 10s 自动同步 · ${networkStatus}`;

  if (status && status.running) {
    $("btnFullAudit").disabled = Boolean(status.running.full_audit);
    $("btnRunLatency").disabled = Boolean(status.running.latency);
    $("btnLatencyAgain").disabled = Boolean(status.running.latency);
    $("btnStartSpeed").disabled = Boolean(status.running.speedtest);
    $("btnRunIp").disabled = Boolean(status.running.ip);
    $("btnRunDns").disabled = Boolean(status.running.dns);
    $("btnRunUnlock").disabled = Boolean(status.running.unlock);
    if ($("btnRunAi")) $("btnRunAi").disabled = Boolean(status.running.ai);
    if ($("btnRunGptDegrade")) $("btnRunGptDegrade").disabled = Boolean(status.running.gpt_degrade);
    updateCanaryButtons(status.running);
  }
}

function scoreTone(score) {
  if (score === null || score === undefined) return "";
  if (score >= 80) return "good";
  if (score >= 60) return "warn";
  return "bad";
}

function renderKpis() {
  const ov = state.overview || {};
  const ip = ov.latest_ip;
  const lat = ov.latest_latency;
  const spd = ov.latest_speed;
  const dns = ov.latest_dns;
  const s24 = ov.stats_24h || {};

  // 1. Exit IP & Fraud Risk / Purity
  if (ip && ip.proxy_ipv4) {
    $("kpiExitIp").textContent = ip.proxy_ipv4;
    $("kpiIpGeo").textContent = `${ip.country || ""} ${ip.city || ""} · ${ip.asn || ""} ${ip.isp || ""}`.trim();
    const riskVal = ip.fraud_risk_score != null ? ip.fraud_risk_score : (ip.purity_score != null ? 100 - ip.purity_score : null);
    $("kpiPurityScore").textContent = riskVal ?? "--";
    $("kpiPurityRing").className = `score-ring ${scoreTone(ip.purity_score)}`;
    const pb = $("kpiPurityBadge");
    pb.textContent = ip.risk_level || "已检测";
    pb.className = `badge ${scoreTone(ip.purity_score)}`;

    const tags = [];
    if (ip.ip_type_label) tags.push(`<span class="tag">${esc(ip.ip_type_label)}</span>`);
    if (ip.native_label) tags.push(`<span class="tag">${esc(ip.native_label)}</span>`);
    tags.push(`<span class="tag">${ip.proxy_ipv6 ? "IPv6 已启用" : "仅 IPv4"}</span>`);
    $("kpiIpTags").innerHTML = tags.join("");
  } else if (lat && lat.exit_ip) {
    $("kpiExitIp").textContent = lat.exit_ip;
  }

  // 2. Latency & Stability
  if (lat) {
    $("kpiLatency").textContent = lat.proxy_avg_ms ?? "--";
    $("kpiLatencySub").textContent = `抖动 ${lat.proxy_jitter_ms ?? "--"} ms · 丢包 ${lat.proxy_loss_pct ?? "--"}% · 直连 ${lat.direct_avg_ms ?? "--"} ms`;
    $("kpiStabilityScore").textContent = lat.stability_score ?? "--";
    $("kpiStabilityRing").className = `score-ring ${scoreTone(lat.stability_score)}`;
    const sb = $("kpiStatusBadge");
    if (lat.status === "healthy") {
      sb.textContent = "节点稳定";
      sb.className = "badge good";
    } else if (lat.status === "degraded") {
      sb.textContent = "存在波动";
      sb.className = "badge warn";
    } else {
      sb.textContent = "连接中断";
      sb.className = "badge bad";
    }
    const up = s24.uptime_pct !== null && s24.uptime_pct !== undefined ? `${s24.uptime_pct}%` : "--";
    const p95 = s24.p95_latency_ms !== null && s24.p95_latency_ms !== undefined ? `${s24.p95_latency_ms} ms` : "--";
    const colo = lat.cf_colo || (ip && ip.cf_colo) || "--";
    $("kpiStabilityTags").innerHTML = `
      <span class="tag">24h 可用率: ${up}</span>
      <span class="tag">P95: ${p95}</span>
      <span class="tag">CF POP: ${esc(colo)}</span>
    `;
  }

  // 3. Privacy Leak (DNS + WebRTC)
  const w = state.webrtcResult;
  const lb = $("kpiLeakBadge");
  const leakTitles = {
    safe: ["全链路零泄露", "good", "安全"],
    rule_geoip_leak: ["常规代理域安全", "info", "仅冷门域预解析"],
    proxy_safe_local_direct: ["代理安全 · 本机直连", "info", "代理无泄露"],
    leak: ["检测到 DNS 泄露！", "bad", "高危警告"],
    error: ["DNS 探测失败", "warn", "待重试"],
  };
  if (dns) {
    let [title, tone, badgeTxt] = leakTitles[dns.verdict] || ["已检测", "info", "已检测"];
    if (w && w.publicLeak) {
      title = "WebRTC 泄露真实 IP！";
      tone = "bad";
      badgeTxt = "发现泄露";
    }
    $("kpiLeakTitle").textContent = title;
    $("kpiLeakTitle").className = `kpi-value ${tone === "good" ? "emerald" : tone === "bad" ? "rose" : tone === "info" ? "cyan" : "amber"}`;
    $("kpiLeakSub").textContent = dns.summary || "";
    lb.textContent = badgeTxt;
    lb.className = `badge ${tone}`;
    const webrtcTag = w ? (w.publicLeak ? "WebRTC: 泄露公网IP" : "WebRTC: 安全") : "WebRTC: 待检测";
    $("kpiLeakTags").innerHTML = `
      <span class="tag">代理 DNS: ${dns.proxy_dns_count || 0} 个</span>
      <span class="tag">本机 DNS: ${dns.system_dns_count || 0} 个</span>
      <span class="tag">${esc(webrtcTag)}</span>
    `;
  }

  // 4. Speedtest
  if (spd) {
    $("kpiDownMbps").textContent = spd.download_mbps ?? "--";
    $("kpiUpMbps").textContent = spd.upload_mbps ?? "--";
    const bb = $("kpiBloatBadge");
    const grade = spd.bufferbloat_grade || "--";
    bb.textContent = `Bufferbloat ${grade}`;
    bb.className = `badge ${grade === "A+" || grade === "A" ? "good" : grade === "B" ? "info" : grade === "C" ? "warn" : grade === "N/A" || grade === "--" ? "" : "bad"}`;
    $("kpiSpeedWhen").textContent = `上次: ${fmtTime(spd.ts, true)}`;
  }
  $("kpiTrafficTag").textContent = `累计测速流量: ${fmtBytes(s24.total_speedtest_bytes || 0)}`;
}

function renderLatencyTargets(lat) {
  if (!lat) return;
  $("latencyDiagnosis").textContent = `${lat.diagnosis || ""}（最近采样: ${fmtTime(lat.ts, true)}）`;
  const targets = lat.targets || [];
  $("targetsGrid").innerHTML = targets
    .map((t) => {
      const cls = t.status || "down";
      const msTxt = t.avg_ms !== null && t.avg_ms !== undefined ? `${t.avg_ms} ms` : "超时";
      const ch = t.channel === "direct" ? '<span class="badge info">直连</span>' : '<span class="badge">代理</span>';
      return `
        <div class="target-tile ${cls}">
          <div class="target-name"><span>${esc(t.name)}</span>${ch}</div>
          <div class="target-ms mono">${msTxt}</div>
          <div class="target-meta">首次 ${t.first_ms ?? "--"}ms · 抖动 ${t.jitter_ms ?? "--"}ms</div>
          <div class="target-meta">丢包 ${t.loss_pct ?? 100}% · ${t.status_code ? "HTTP " + t.status_code : esc(t.error || "失败")}</div>
        </div>
      `;
    })
    .join("");
}

function renderHistoryStats(summary) {
  if (!summary) return;
  $("stSamples").textContent = `${summary.samples ?? 0} 次`;
  $("stUptime").textContent = summary.uptime_pct != null ? `${summary.uptime_pct}%` : "--";
  $("stAvgLat").textContent = summary.avg_latency_ms != null ? `${summary.avg_latency_ms} ms` : "--";
  $("stP95Lat").textContent = summary.p95_latency_ms != null ? `${summary.p95_latency_ms} ms` : "--";
  $("stJitter").textContent = summary.avg_jitter_ms != null ? `${summary.avg_jitter_ms} ms` : "--";
  $("stLoss").textContent = summary.avg_loss_pct != null ? `${summary.avg_loss_pct}%` : "--";
  $("stIpChanges").textContent = `${summary.ip_changes ?? 0} 次`;
}

/* ==================== Custom High-DPI Interactive Latency Chart ==================== */

let chartGeom = null;

function drawLatencyChart(points, hoverIdx = -1) {
  const canvas = $("latencyChart");
  if (!canvas) return;
  const dpr = window.devicePixelRatio || 1;
  const rect = canvas.getBoundingClientRect();
  const w = Math.max(300, Math.floor(rect.width));
  const h = 250;
  canvas.width = w * dpr;
  canvas.height = h * dpr;

  const ctx = canvas.getContext("2d");
  ctx.scale(dpr, dpr);
  ctx.clearRect(0, 0, w, h);

  const pad = { top: 18, right: 18, bottom: 28, left: 48 };
  const plotW = w - pad.left - pad.right;
  const plotH = h - pad.top - pad.bottom;

  if (!points || points.length === 0) {
    ctx.fillStyle = "#64748b";
    ctx.font = "13px sans-serif";
    ctx.textAlign = "center";
    ctx.fillText("暂无历史延迟采样，点击「立即采样」或等待后台自动采集", w / 2, h / 2);
    chartGeom = null;
    return;
  }

  const allVals = [];
  for (const p of points) {
    if (p.proxy_avg_ms != null) allVals.push(p.proxy_avg_ms);
    if (p.direct_avg_ms != null) allVals.push(p.direct_avg_ms);
    if (p.proxy_jitter_ms != null) allVals.push(p.proxy_jitter_ms);
  }
  const rawMax = allVals.length ? Math.max(...allVals) : 200;
  const yMax = Math.max(50, Math.ceil((rawMax * 1.18) / 25) * 25);

  const xOf = (i) => pad.left + (points.length === 1 ? plotW / 2 : (i / (points.length - 1)) * plotW);
  const yOf = (v) => pad.top + plotH - (Math.min(v, yMax) / yMax) * plotH;

  // Horizontal grid + Y labels (theme-aware)
  const cs = getComputedStyle(document.documentElement);
  const cGrid = cs.getPropertyValue("--chart-grid").trim() || "rgba(15, 23, 42, 0.08)";
  const cText = cs.getPropertyValue("--chart-text").trim() || "#64748b";
  const cCross = cs.getPropertyValue("--chart-crosshair").trim() || "rgba(15, 23, 42, 0.25)";
  const cFillTop = cs.getPropertyValue("--chart-fill-top").trim() || "rgba(2, 132, 199, 0.16)";
  const cFillBot = cs.getPropertyValue("--chart-fill-bot").trim() || "rgba(2, 132, 199, 0.0)";
  const cCyan = cs.getPropertyValue("--cyan").trim() || "#0284c7";
  const cEmerald = cs.getPropertyValue("--emerald").trim() || "#059669";
  const cAmber = cs.getPropertyValue("--amber").trim() || "#d97706";
  const cRose = cs.getPropertyValue("--rose").trim() || "#e11d48";

  ctx.strokeStyle = cGrid;
  ctx.lineWidth = 1;
  ctx.fillStyle = cText;
  ctx.font = "11px Consolas, monospace";
  ctx.textAlign = "right";
  const ticks = 4;
  for (let i = 0; i <= ticks; i++) {
    const val = Math.round((yMax / ticks) * i);
    const y = yOf(val);
    ctx.beginPath();
    ctx.moveTo(pad.left, y);
    ctx.lineTo(w - pad.right, y);
    ctx.stroke();
    ctx.fillText(`${val}`, pad.left - 8, y + 4);
  }

  // X-axis time labels
  ctx.textAlign = "center";
  const xLabelCount = Math.min(6, points.length);
  for (let k = 0; k < xLabelCount; k++) {
    const idx = xLabelCount === 1 ? 0 : Math.round((k / (xLabelCount - 1)) * (points.length - 1));
    ctx.fillText(fmtTime(points[idx].ts, state.historyHours > 24), xOf(idx), h - 8);
  }

  // Helper to draw a series
  function drawSeries(key, color, dashed = false, fill = false) {
    ctx.save();
    ctx.strokeStyle = color;
    ctx.lineWidth = dashed ? 1.5 : 2.2;
    if (dashed) ctx.setLineDash([5, 4]);

    let started = false;
    let firstX = 0;
    let lastX = 0;
    ctx.beginPath();
    points.forEach((p, i) => {
      const v = p[key];
      if (v == null) {
        started = false;
        return;
      }
      const x = xOf(i);
      const y = yOf(v);
      if (!started) {
        ctx.moveTo(x, y);
        firstX = x;
        started = true;
      } else {
        ctx.lineTo(x, y);
      }
      lastX = x;
    });
    ctx.stroke();

    if (fill && started) {
      ctx.lineTo(lastX, pad.top + plotH);
      ctx.lineTo(firstX, pad.top + plotH);
      ctx.closePath();
      const grad = ctx.createLinearGradient(0, pad.top, 0, pad.top + plotH);
      grad.addColorStop(0, cFillTop);
      grad.addColorStop(1, cFillBot);
      ctx.fillStyle = grad;
      ctx.fill();
    }
    ctx.restore();
  }

  drawSeries("proxy_jitter_ms", cAmber, true, false);
  drawSeries("direct_avg_ms", cEmerald, true, false);
  drawSeries("proxy_avg_ms", cCyan, false, true);

  // Mark loss or outage points in rose
  points.forEach((p, i) => {
    if ((p.proxy_loss_pct || 0) > 0 || p.status === "down") {
      const x = xOf(i);
      const y = p.proxy_avg_ms != null ? yOf(p.proxy_avg_ms) : pad.top + 8;
      ctx.beginPath();
      ctx.arc(x, y, 4.5, 0, Math.PI * 2);
      ctx.fillStyle = cRose;
      ctx.fill();
    }
  });

  // Hover crosshair
  if (hoverIdx >= 0 && hoverIdx < points.length) {
    const p = points[hoverIdx];
    const x = xOf(hoverIdx);
    ctx.save();
    ctx.strokeStyle = cCross;
    ctx.setLineDash([3, 3]);
    ctx.beginPath();
    ctx.moveTo(x, pad.top);
    ctx.lineTo(x, pad.top + plotH);
    ctx.stroke();
    ctx.restore();

    if (p.proxy_avg_ms != null) {
      ctx.beginPath();
      ctx.arc(x, yOf(p.proxy_avg_ms), 5, 0, Math.PI * 2);
      ctx.fillStyle = cCyan;
      ctx.fill();
      ctx.strokeStyle = "#fff";
      ctx.lineWidth = 1.5;
      ctx.stroke();
    }
  }

  chartGeom = { pad, plotW, plotH, points, xOf };
}

function bindChartHover() {
  const canvas = $("latencyChart");
  const tooltip = $("chartTooltip");
  canvas.addEventListener("mousemove", (e) => {
    if (!chartGeom || !chartGeom.points.length) return;
    const rect = canvas.getBoundingClientRect();
    const mx = e.clientX - rect.left;
    const { pad, plotW, points } = chartGeom;
    let idx = 0;
    if (points.length > 1) {
      const ratio = (mx - pad.left) / Math.max(1, plotW);
      idx = Math.max(0, Math.min(points.length - 1, Math.round(ratio * (points.length - 1))));
    }
    drawLatencyChart(points, idx);
    const p = points[idx];
    tooltip.innerHTML = `
      <div style="font-weight:700;margin-bottom:4px;">${fmtTime(p.ts, true)}</div>
      <div>代理延迟: <span class="mono cyan">${p.proxy_avg_ms ?? "超时"} ms</span></div>
      <div>代理抖动: <span class="mono amber">${p.proxy_jitter_ms ?? "--"} ms</span></div>
      <div>代理丢包: <span class="mono ${(p.proxy_loss_pct || 0) > 0 ? "rose" : "emerald"}">${p.proxy_loss_pct ?? "--"}%</span></div>
      <div>直连基准: <span class="mono emerald">${p.direct_avg_ms ?? "--"} ms</span></div>
      ${p.exit_ip ? `<div>出口 IP: <span class="mono">${esc(p.exit_ip)}</span></div>` : ""}
    `;
    tooltip.classList.remove("hidden");
    const tipX = Math.min(rect.width - 195, Math.max(12, mx + 14));
    tooltip.style.left = `${tipX}px`;
    tooltip.style.top = `14px`;
  });

  canvas.addEventListener("mouseleave", () => {
    tooltip.classList.add("hidden");
    drawLatencyChart(state.latencyPoints, -1);
  });
}

/* ==================== Speedtest Renderer ==================== */

function renderSpeedtest(spd, historyItems) {
  if (spd) {
    $("spDown").textContent = spd.download_mbps ?? "--";
    $("spUp").textContent = spd.upload_mbps ?? "--";
    $("spUnloaded").textContent = `${spd.unloaded_ms ?? "--"} ms / ±${spd.unloaded_jitter_ms ?? "--"}`;
    $("spColo").textContent = `Cloudflare POP: ${spd.cf_colo || "--"} · 消耗 ${fmtBytes(spd.bytes_used)}`;

    const g = spd.bufferbloat_grade || "--";
    const gb = $("spBloatGrade");
    gb.textContent = `评级 ${g}`;
    gb.className = `badge ${g === "A+" || g === "A" ? "good" : g === "B" ? "info" : g === "C" ? "warn" : g === "N/A" || g === "--" ? "" : "bad"}`;

    const maxLat = Math.max(spd.unloaded_ms || 0, spd.loaded_down_ms || 0, spd.loaded_up_ms || 0, 100);
    $("bloatBarIdle").style.width = `${Math.min(100, ((spd.unloaded_ms || 0) / maxLat) * 100)}%`;
    $("bloatBarDown").style.width = `${Math.min(100, ((spd.loaded_down_ms || 0) / maxLat) * 100)}%`;
    $("bloatBarUp").style.width = `${Math.min(100, ((spd.loaded_up_ms || 0) / maxLat) * 100)}%`;
    $("bloatValIdle").textContent = spd.unloaded_ms != null ? `${spd.unloaded_ms} ms` : "-- ms";
    $("bloatValDown").textContent = spd.loaded_down_ms != null ? `${spd.loaded_down_ms} ms` : "-- ms";
    $("bloatValUp").textContent = spd.loaded_up_ms != null ? `${spd.loaded_up_ms} ms` : "-- ms";

    if (spd.bufferbloat_delta_ms != null) {
      $("spBloatHint").textContent = `满载最大延迟增量 +${spd.bufferbloat_delta_ms} ms。${
        spd.bufferbloat_delta_ms < 35
          ? "表现优秀：满载传输几乎不影响交互延迟。"
          : spd.bufferbloat_delta_ms < 120
          ? "表现良好：大流量下载时延迟轻微上升。"
          : "存在明显拥塞膨胀：高负载时延迟飙升，说明节点带宽或队列较紧张。"
      }`;
    }
  }

  if (historyItems && historyItems.length) {
    $("speedHistoryBody").innerHTML = [...historyItems]
      .reverse()
      .slice(0, 10)
      .map(
        (item) => `
      <tr>
        <td class="mono">${fmtTime(item.ts, true)}</td>
        <td>${esc(item.preset_label || item.preset)}</td>
        <td class="mono cyan">${item.download_mbps ?? "--"} Mbps</td>
        <td class="mono violet">${item.upload_mbps ?? "--"} Mbps</td>
        <td><span class="badge">${esc(item.bufferbloat_grade || "--")}</span></td>
        <td class="mono">${fmtBytes(item.bytes_used)}</td>
      </tr>
    `
      )
      .join("");
  }
}

/* ==================== Authoritative 4-Database Scorecard ==================== */

function renderAuthoritativeGrid(ip) {
  const grid = $("authSourcesGrid");
  if (!grid) return;
  if (!ip || !ip.proxy_ipv4) {
    grid.innerHTML = '<div class="empty-cell">等待执行 IP 体检...</div>';
    return;
  }
  const auth = ip.authoritative || {};
  const scam = auth.scamalytics || { status: "error", message: "暂无数据" };
  const abuse = auth.abuseipdb || { status: "no_key", message: "未配置 API Key" };
  const ipqs = auth.ipqs || { status: "no_key", message: "未配置 API Key" };
  const ipinfo = auth.ipinfo || { status: "error", message: "暂无数据" };

  const cards = [];

  // 1. Scamalytics
  if (scam.status === "ok") {
    const s = scam.score ?? 0;
    const tone = s < 25 ? "good" : s < 60 ? "warn" : "bad";
    const px = scam.proxies || {};
    const flags = [
      ["VPN", px.vpn],
      ["Tor", px.tor],
      ["代理", px.public_proxy || px.web_proxy],
      ["机房", px.server],
      ["外部黑名单", scam.is_blacklisted_external],
    ];
    cards.push(`
      <div class="auth-card ok-${tone}">
        <div>
          <div class="auth-head">
            <span class="auth-title">Scamalytics</span>
            <span class="badge ${tone}">${scam.mode === "api" ? "官方 API" : "公开实时"}</span>
          </div>
          <div class="auth-score mono ${tone === "good" ? "emerald" : tone === "warn" ? "amber" : "rose"}" style="margin-top:8px;">
            ${s} <small>/ 100 · ${esc(scam.risk || "low")}</small>
          </div>
          <div class="auth-meta" style="margin-top:4px;">${esc(scam.org || ip.org || "--")} ${scam.asn ? `(AS${esc(String(scam.asn).replace(/^AS/i, ""))})` : ""}</div>
          <div class="auth-tags" style="margin-top:8px;">
            ${flags.map(([k, v]) => `<span class="tag">${esc(k)}: <strong class="${v ? (k === "机房" ? "cyan" : "rose") : "emerald"}">${v ? "是" : "否"}</strong></span>`).join("")}
          </div>
        </div>
        <div class="auth-foot">
          <a class="ext-link" href="${esc(scam.url || `https://scamalytics.com/ip/${ip.proxy_ipv4}`)}" target="_blank" rel="noopener">查看原文 ↗</a>
          <span style="color:var(--text-dim)">0~24 为低风险</span>
        </div>
      </div>
    `);
  } else {
    cards.push(`
      <div class="auth-card pending">
        <div>
          <div class="auth-head">
            <span class="auth-title">Scamalytics</span>
            <span class="badge warn">${scam.status === "auth_error" ? "Key 无效" : "暂不可用"}</span>
          </div>
          <div class="auth-meta" style="margin-top:10px;">${esc(scam.message || "查询失败")}</div>
        </div>
        <div class="auth-foot">
          <button class="btn btn-xs btn-secondary js-open-keys">配置 API Key</button>
          <a class="ext-link" href="https://scamalytics.com/ip/api/pricing" target="_blank" rel="noopener">免费申请 ↗</a>
        </div>
      </div>
    `);
  }

  // 2. AbuseIPDB
  if (abuse.status === "ok") {
    const s = abuse.abuseConfidenceScore ?? 0;
    const tone = s === 0 ? "good" : s < 30 ? "warn" : "bad";
    cards.push(`
      <div class="auth-card ok-${tone}">
        <div>
          <div class="auth-head">
            <span class="auth-title">AbuseIPDB</span>
            <span class="badge ${tone}">官方 API</span>
          </div>
          <div class="auth-score mono ${tone === "good" ? "emerald" : tone === "warn" ? "amber" : "rose"}" style="margin-top:8px;">
            ${s}% <small>滥用置信度</small>
          </div>
          <div class="auth-meta" style="margin-top:4px;">近 90 天举报 ${abuse.totalReports ?? 0} 次（${abuse.numDistinctUsers ?? 0} 个来源）</div>
          <div class="auth-tags" style="margin-top:8px;">
            ${abuse.usageType ? `<span class="tag">${esc(abuse.usageType)}</span>` : ""}
            <span class="tag">白名单: ${abuse.isWhitelisted ? "是" : "否"}</span>
            <span class="tag">Tor: ${abuse.isTor ? "是" : "否"}</span>
          </div>
        </div>
        <div class="auth-foot">
          <a class="ext-link" href="https://www.abuseipdb.com/check/${esc(ip.proxy_ipv4)}" target="_blank" rel="noopener">查看详情 ↗</a>
          <span style="color:var(--text-dim)">0% 为零举报</span>
        </div>
      </div>
    `);
  } else {
    const badgeTxt = abuse.status === "no_key" ? "待配置 Key" : abuse.status === "auth_error" ? "Key 无效" : abuse.status === "rate_limited" ? "额度已满" : "查询失败";
    cards.push(`
      <div class="auth-card pending">
        <div>
          <div class="auth-head">
            <span class="auth-title">AbuseIPDB</span>
            <span class="badge ${abuse.status === "auth_error" ? "bad" : ""}">${badgeTxt}</span>
          </div>
          <div class="auth-meta" style="margin-top:10px;">${esc(abuse.message || "填入免费 Key 即可接入全球企业蜜罐举报数据（免费 1,000 次/天）")}</div>
        </div>
        <div class="auth-foot">
          <button class="btn btn-xs btn-secondary js-open-keys">去填 Key</button>
          <a class="ext-link" href="https://www.abuseipdb.com/account/api" target="_blank" rel="noopener">免费申请 ↗</a>
        </div>
      </div>
    `);
  }

  // 3. IPQualityScore (IPQS)
  if (ipqs.status === "ok") {
    const s = ipqs.fraud_score ?? 0;
    const tone = s < 30 ? "good" : s < 75 ? "warn" : "bad";
    const flags = [
      ["Proxy", ipqs.proxy],
      ["VPN", ipqs.vpn],
      ["Tor", ipqs.tor],
      ["Bot", ipqs.bot_status],
      ["近期滥用", ipqs.recent_abuse],
    ];
    cards.push(`
      <div class="auth-card ok-${tone}">
        <div>
          <div class="auth-head">
            <span class="auth-title">IPQualityScore</span>
            <span class="badge ${tone}">官方 API</span>
          </div>
          <div class="auth-score mono ${tone === "good" ? "emerald" : tone === "warn" ? "amber" : "rose"}" style="margin-top:8px;">
            ${s} <small>/ 100 Fraud</small>
          </div>
          <div class="auth-meta" style="margin-top:4px;">${esc(ipqs.connection_type || ipqs.ISP || "--")}</div>
          <div class="auth-tags" style="margin-top:8px;">
            ${flags.map(([k, v]) => `<span class="tag">${esc(k)}: <strong class="${v ? "rose" : "emerald"}">${v ? "是" : "否"}</strong></span>`).join("")}
          </div>
        </div>
        <div class="auth-foot">
          <a class="ext-link" href="https://www.ipqualityscore.com/free-ip-lookup-proxy-vpn-test/lookup/${esc(ip.proxy_ipv4)}" target="_blank" rel="noopener">查看详情 ↗</a>
          <span style="color:var(--text-dim)">&lt;30 为极低风险</span>
        </div>
      </div>
    `);
  } else {
    const badgeTxt = ipqs.status === "no_key" ? "待配置 Key" : ipqs.status === "auth_error" ? "Key 无效" : ipqs.status === "rate_limited" ? "额度已满" : "查询失败";
    cards.push(`
      <div class="auth-card pending">
        <div>
          <div class="auth-head">
            <span class="auth-title">IPQualityScore</span>
            <span class="badge ${ipqs.status === "auth_error" ? "bad" : ""}">${badgeTxt}</span>
          </div>
          <div class="auth-meta" style="margin-top:10px;">${esc(ipqs.message || "填入免费 Key 解锁商业 Fraud Score 与住宅代理池检测（免费 5,000 次/月）")}</div>
        </div>
        <div class="auth-foot">
          <button class="btn btn-xs btn-secondary js-open-keys">去填 Key</button>
          <a class="ext-link" href="https://www.ipqualityscore.com/create-account" target="_blank" rel="noopener">免费申请 ↗</a>
        </div>
      </div>
    `);
  }

  // 4. IPinfo
  if (ipinfo.status === "ok") {
    const priv = ipinfo.privacy || null;
    cards.push(`
      <div class="auth-card ok-good">
        <div>
          <div class="auth-head">
            <span class="auth-title">IPinfo</span>
            <span class="badge good">${ipinfo.mode === "api" ? "官方 Token" : "公开接口"}</span>
          </div>
          <div class="auth-score mono cyan" style="font-size:1.15rem; margin-top:8px;">
            ${esc(ipinfo.country || "--")} · ${esc(ipinfo.city || ipinfo.region || "--")}
          </div>
          <div class="auth-meta" style="margin-top:4px;">${esc(ipinfo.org || "--")}</div>
          <div class="auth-tags" style="margin-top:8px;">
            ${ipinfo.hostname ? `<span class="tag mono">${esc(ipinfo.hostname)}</span>` : ""}
            ${priv ? `<span class="tag">VPN:${priv.vpn ? "是" : "否"} Proxy:${priv.proxy ? "是" : "否"} Hosting:${priv.hosting ? "是" : "否"}</span>` : `<span class="tag">时区: ${esc(ipinfo.timezone || "--")}</span>`}
          </div>
        </div>
        <div class="auth-foot">
          <a class="ext-link" href="https://ipinfo.io/${esc(ip.proxy_ipv4)}" target="_blank" rel="noopener">查看详情 ↗</a>
          <span style="color:var(--text-dim)">权威 ASN / 地理库</span>
        </div>
      </div>
    `);
  } else {
    const badgeTxt = ipinfo.status === "rate_limited" ? "限流 429" : ipinfo.status === "auth_error" ? "Token 无效" : "暂不可用";
    cards.push(`
      <div class="auth-card pending">
        <div>
          <div class="auth-head">
            <span class="auth-title">IPinfo</span>
            <span class="badge ${ipinfo.status === "auth_error" ? "bad" : "warn"}">${badgeTxt}</span>
          </div>
          <div class="auth-meta" style="margin-top:10px;">${esc(ipinfo.message || "免费公开接口可能限流，填入免费 Token 享 50,000 次/月")}</div>
        </div>
        <div class="auth-foot">
          <button class="btn btn-xs btn-secondary js-open-keys">去填 Token</button>
          <a class="ext-link" href="https://ipinfo.io/signup" target="_blank" rel="noopener">免费申请 ↗</a>
        </div>
      </div>
    `);
  }

  grid.innerHTML = cards.join("");
  grid.querySelectorAll(".js-open-keys").forEach((btn) => {
    btn.addEventListener("click", () => openSettings(true));
  });
}

/* ==================== IP Quality & DNSBL Renderer ==================== */

function renderIpReport(ip, historyItems) {
  renderAuthoritativeGrid(ip);
  if (ip) {
    $("ipProxyV4").textContent = ip.proxy_ipv4 || "获取失败";
    $("ipProxyMeta").textContent = ip.proxy_ipv4
      ? `${ip.country || ""} ${ip.region || ""} ${ip.city || ""} (${ip.country_code || "--"})`.trim()
      : ip.error || "";

    $("ipDirectV4").textContent = ip.direct_ipv4 || "未获取";
    const di = ip.direct_info || {};
    $("ipDirectMeta").textContent = ip.same_as_direct
      ? "⚠️ 与代理出口 IP 相同（可能未走代理或处于全局直连）"
      : `${di.country || ""} ${di.city || ""} · ${di.isp || ""}`.trim() || "直连基准";

    $("ipProxyV6").textContent = ip.proxy_ipv6 || "未启用 / 仅 IPv4";
    $("ipPtrMeta").textContent = `PTR: ${ip.ptr || "无反向解析记录"}`;

    const kvs = [
      ["ASN", ip.asn || "--"],
      ["组织 / ISP", ip.isp || ip.org || "--"],
      ["IP 类型", ip.ip_type_label || "--"],
      ["原生 / 广播", ip.native_label || "--"],
      ["ASN 注册国 / 类型", `${ip.asn_country || "--"} / ${ip.asn_type || "--"}`],
      ["网段滥用率", ip.abuser_score_raw || (ip.abuser_rate != null ? String(ip.abuser_rate) : "--")],
      ["路由前缀", ip.asn_route || "--"],
      ["时区", ip.timezone || "--"],
      ["CF 落地节点", ip.cf_colo || "--"],
    ];
    $("ipKvGrid").innerHTML = kvs
      .map(([k, v]) => `<div class="kv-item"><div class="kv-k">${esc(k)}</div><div class="kv-v mono">${esc(v)}</div></div>`)
      .join("");

    const flags = ip.flags || {};
    const flagDefs = [
      ["is_datacenter", "机房 IDC", true],
      ["is_proxy", "代理 Proxy", true],
      ["is_vpn", "VPN", true],
      ["is_tor", "Tor 出口", true],
      ["is_abuser", "滥用记录", true],
      ["is_crawler", "爬虫特征", true],
      ["is_mobile", "移动网络", false],
    ];
    $("ipFlagsWrap").innerHTML = flagDefs
      .map(([k, label, badIfTrue]) => {
        const active = Boolean(flags[k]);
        const cls = active ? (badIfTrue ? "bad" : "info") : "good";
        return `<span class="badge ${cls}">${esc(label)}: ${active ? "是" : "否"}</span>`;
      })
      .join("");

    const votes = ip.country_votes || {};
    const voteHtml = Object.entries(votes)
      .map(([src, cc]) => `<span class="tag">${esc(src)}: <strong class="mono">${esc(cc)}</strong></span>`)
      .join("");
    $("ipConsensusWrap").innerHTML = voteHtml || '<span class="tag">暂无多源投票数据</span>';

    const bd = ip.score_breakdown || [];
    $("ipBreakdownList").innerHTML = bd.length
      ? bd
          .map(
            (b) => `
          <div class="breakdown-item">
            <div>
              <div style="font-weight:600;">${esc(b.label)}</div>
              <div class="breakdown-detail">${esc(b.detail || "")}</div>
            </div>
            <span class="badge ${b.level === "good" ? "good" : b.level === "bad" ? "bad" : b.level === "warn" ? "warn" : "info"} mono">
              ${b.delta === 0 ? "正常" : b.delta}
            </span>
          </div>
        `
          )
          .join("")
      : '<div class="empty-cell">暂无评分明细</div>';

    // DNSBL
    const dnsbl = ip.dnsbl || [];
    const listed = ip.dnsbl_listed || 0;
    const checked = ip.dnsbl_checked || 0;
    const dbBadge = $("dnsblSummaryBadge");
    dbBadge.textContent = listed === 0 ? `0 / ${checked} 清白` : `命中 ${listed} / ${checked}`;
    dbBadge.className = `badge ${listed === 0 ? "good" : "bad"}`;

    $("dnsblGrid").innerHTML = dnsbl
      .map((z) => {
        const cls = z.status === "clean" ? "good" : z.status === "listed" ? "bad" : "";
        return `
          <div class="dnsbl-item">
            <div>
              <div style="font-weight:600;">${esc(z.name)}</div>
              <div style="font-size:0.7rem;color:var(--text-dim)" class="mono">${esc(z.zone)}</div>
            </div>
            <span class="badge ${cls}">${esc(z.note)}</span>
          </div>
        `;
      })
      .join("");
  }

  if (historyItems && historyItems.length) {
    $("ipHistoryBody").innerHTML = historyItems
      .slice(0, 12)
      .map(
        (h) => `
      <tr>
        <td class="mono">${fmtTime(h.ts, true)}</td>
        <td class="mono">${esc(h.proxy_ipv4 || "--")}</td>
        <td>${esc(h.country_code || "--")} · ${esc(h.ip_type || "--")}</td>
        <td><span class="badge ${scoreTone(h.purity_score)} mono">${h.purity_score ?? "--"}</span></td>
        <td class="mono">${h.dnsbl_listed || 0}/${h.dnsbl_checked || 0}</td>
      </tr>
    `
      )
      .join("");
  }
}

/* ==================== DNS Leak Renderer ==================== */

function renderDnsReport(dns) {
  if (!dns) return;
  const banner = $("dnsVerdictBanner");
  const mapTone = {
    safe: ["good", "全链路 DNS 零泄露"],
    rule_geoip_leak: ["info", "标准代理域（ipleak.net）零泄露 · 仅冷门域触发 GEOIP 预解析"],
    proxy_safe_local_direct: ["info", "代理通道 DNS 无泄露（本机直连未走代理）"],
    leak: ["bad", "⚠️ 检测到真实 DNS 泄露！"],
    error: ["warn", "DNS 探测未能完成"],
  };
  const [tone, title] = mapTone[dns.verdict] || ["info", dns.verdict];
  banner.className = `verdict-banner ${tone}`;
  $("dnsVerdictTitle").textContent = title;
  $("dnsVerdictDesc").textContent = dns.summary || "";

  const renderResolverCards = (list, isProxyPath) => {
    if (!list || !list.length) return '<div class="empty-cell">未捕获到解析器</div>';
    return list
      .map((r) => {
        const isUnlistedGeoip = isProxyPath && r.probe_type === "unlisted" && r.is_domestic && dns.verdict === "rule_geoip_leak";
        const bad = isProxyPath ? (r.is_domestic && !isUnlistedGeoip) || r.ecs_leaked : dns.proxy_mode === "direct" && r.is_domestic;
        const badge = r.ecs_leaked
          ? '<span class="badge bad">ECS 泄露</span>'
          : isUnlistedGeoip
          ? '<span class="badge warn">冷门域 GEOIP 预解析</span>'
          : bad
          ? '<span class="badge bad">国内 DNS 泄露</span>'
          : r.is_domestic
          ? '<span class="badge warn">本地运营商</span>'
          : '<span class="badge good">海外/安全</span>';
        return `
          <div class="resolver-card ${bad ? "leak" : ""}">
            <div class="resolver-ip"><span class="mono">${esc(r.ip)}</span>${badge}</div>
            <div class="resolver-geo">${esc(r.geo || "未知运营商")} ${r.source ? `· ${esc(r.source)}` : ""}</div>
            ${r.edns_ip ? `<div class="resolver-geo mono">EDNS Subnet: ${esc(r.edns_ip)} (${esc(r.edns_geo || "")})</div>` : ""}
          </div>
        `;
      })
      .join("");
  };

  $("proxyResolversList").innerHTML = renderResolverCards(dns.proxy_resolvers, true);
  $("systemResolversList").innerHTML = renderResolverCards(dns.system_resolvers, false);

  const osDns = (dns.os_configured_dns || []).join(", ") || "自动";
  const w = dns.whoami || {};
  $("dnsOsMeta").textContent = `Windows 网卡 DNS: ${osDns} | Akamai Whoami: ${w.akamai_resolver_ip || "--"} | Google Whoami: ${w.google_resolver_ip || "--"}`;

  $("dnsAdviceList").innerHTML = (dns.recommendations || []).map((a) => `<li>${esc(a)}</li>`).join("");
}

/* ==================== Real Browser WebRTC STUN Leak Detector ==================== */

function isPrivateIp(ip) {
  if (!ip) return true;
  if (ip.endsWith(".local")) return true;
  if (/^(10\.|127\.|192\.168\.|169\.254\.|172\.(1[6-9]|2\d|3[0-1])\.)/.test(ip)) return true;
  if (/^(fe80:|fc|fd|::1)/i.test(ip)) return true;
  return false;
}

async function runBrowserWebRTCTest() {
  const banner = $("webrtcVerdictBanner");
  banner.className = "verdict-banner info";
  $("webrtcVerdictTitle").textContent = "正在通过浏览器 STUN 探测 WebRTC ICE 候选地址...";
  $("webrtcVerdictDesc").textContent = "通常需要 2~3 秒...";

  if (typeof RTCPeerConnection === "undefined") {
    banner.className = "verdict-banner good";
    $("webrtcVerdictTitle").textContent = "浏览器已禁用 WebRTC";
    $("webrtcVerdictDesc").textContent = "当前环境不支持 RTCPeerConnection，不存在 WebRTC 泄露风险。";
    return;
  }

  const found = new Map();
  try {
    const pc = new RTCPeerConnection({
      iceServers: [
        { urls: "stun:stun.l.google.com:19302" },
        { urls: "stun:stun.cloudflare.com:3478" },
      ],
    });
    pc.createDataChannel("netpulse-probe");

    await new Promise((resolve) => {
      const timer = setTimeout(resolve, 3200);
      pc.onicecandidate = (ev) => {
        if (!ev || !ev.candidate) {
          clearTimeout(timer);
          resolve();
          return;
        }
        const c = ev.candidate.candidate || "";
        // Parse standard SDP candidate fields: candidate:foundation component protocol priority ip port typ type
        const m = c.match(/candidate:\S+\s+\d+\s+(\w+)\s+\d+\s+([0-9a-fA-F:.]+|[a-zA-Z0-9-]+\.local)\s+(\d+)\s+typ\s+(\w+)/);
        if (m) {
          const [, proto, addr, port, typ] = m;
          const key = `${addr}|${typ}`;
          if (!found.has(key)) {
            found.set(key, { proto: proto.toUpperCase(), addr, port, typ, isPrivate: isPrivateIp(addr), isMdns: addr.endsWith(".local") });
          }
        }
      };
      pc.createOffer()
        .then((offer) => pc.setLocalDescription(offer))
        .catch(() => resolve());
    });
    pc.close();
  } catch (err) {
    banner.className = "verdict-banner warn";
    $("webrtcVerdictTitle").textContent = "WebRTC 探测受浏览器策略限制";
    $("webrtcVerdictDesc").textContent = String(err);
    return;
  }

  const candidates = Array.from(found.values());
  const ov = state.overview || {};
  const directIp = (ov.latest_ip && ov.latest_ip.direct_ipv4) || (ov.latest_dns && ov.latest_dns.direct_ip) || null;
  const proxyIp = (ov.latest_ip && ov.latest_ip.proxy_ipv4) || (ov.latest_dns && ov.latest_dns.proxy_ip) || null;

  const publicCands = candidates.filter((c) => !c.isPrivate && !c.isMdns);
  const lanCands = candidates.filter((c) => c.isPrivate && !c.isMdns);

  let publicLeak = false;
  let matchesProxy = false;
  for (const c of publicCands) {
    if (directIp && c.addr === directIp && proxyIp && directIp !== proxyIp) {
      publicLeak = true;
    } else if (proxyIp && c.addr === proxyIp) {
      matchesProxy = true;
    } else if (proxyIp && c.addr !== proxyIp && !c.addr.includes(":")) {
      // Exposed a public IPv4 different from proxy exit IP!
      publicLeak = true;
    }
  }

  state.webrtcResult = { candidates, publicLeak, matchesProxy, lanExposed: lanCands.length > 0 };

  const advice = [];
  if (publicLeak) {
    banner.className = "verdict-banner bad";
    $("webrtcVerdictTitle").textContent = "⚠️ 警告：WebRTC 泄露了真实公网 IP！";
    $("webrtcVerdictDesc").textContent = `浏览器 UDP STUN 请求绕过了 HTTP 代理，直接暴露了非代理出口公网 IP（对比代理出口 ${proxyIp || "--"}）。`;
    advice.push("如果使用 Clash/Mihomo，建议开启 TUN 模式代理 UDP 流量，或在浏览器安装 WebRTC Control 插件");
    advice.push("Chrome/Edge 可在代理插件（如 SwitchyOmega）中设置「WebRTC 策略：禁用非代理 UDP」");
  } else if (publicCands.length === 0) {
    banner.className = "verdict-banner good";
    $("webrtcVerdictTitle").textContent = "WebRTC 安全（未暴露公网 IP）";
    $("webrtcVerdictDesc").textContent = lanCands.length
      ? "未泄露公网 IP，但暴露了局域网内网 IP（普通场景风险较低）。"
      : "浏览器仅返回 mDNS 匿名地址或已拦截 STUN，隐私保护优秀。";
    advice.push("当前浏览器 WebRTC 不会向网站泄露你的真实直连公网地址");
  } else if (matchesProxy) {
    banner.className = "verdict-banner good";
    $("webrtcVerdictTitle").textContent = "WebRTC 安全（已通过代理出口）";
    $("webrtcVerdictDesc").textContent = `STUN 返回的公网地址与你的代理出口 IP（${proxyIp}）一致，UDP 流量已正确代理。`;
    advice.push("代理节点的 UDP 转发与 WebRTC 一致性表现良好");
  } else {
    banner.className = "verdict-banner info";
    $("webrtcVerdictTitle").textContent = "已捕获公网 STUN 候选地址";
    $("webrtcVerdictDesc").textContent = "请先运行 IP 检测获取代理/直连 IP 基准，以便自动判断是否泄露。";
  }

  $("webrtcCandidatesList").innerHTML = candidates.length
    ? candidates
        .map((c) => {
          const isLeakIp = !c.isPrivate && !c.isMdns && directIp && c.addr === directIp && proxyIp && directIp !== proxyIp;
          const badge = isLeakIp
            ? '<span class="badge bad">真实直连 IP 泄露</span>'
            : c.isMdns
            ? '<span class="badge good">mDNS 匿名保护</span>'
            : c.isPrivate
            ? '<span class="badge warn">局域网 IP</span>'
            : proxyIp && c.addr === proxyIp
            ? '<span class="badge good">代理出口 IP</span>'
            : '<span class="badge info">公网 IP</span>';
          return `
            <div class="resolver-card ${isLeakIp ? "leak" : ""}">
              <div class="resolver-ip"><span class="mono">${esc(c.addr)}:${esc(c.port)}</span>${badge}</div>
              <div class="resolver-geo">协议 ${esc(c.proto)} · 类型 ${esc(c.typ)}</div>
            </div>
          `;
        })
        .join("")
    : '<div class="empty-cell">未捕获到任何 ICE 地址（已被浏览器严格屏蔽）</div>';

  $("webrtcAdviceList").innerHTML = advice.map((a) => `<li>${esc(a)}</li>`).join("");
  renderKpis();
}

/* ==================== AI Readiness (Anti-Degrade / Anti-Ban) Renderer ==================== */

function gradeTone(grade) {
  if (grade === "S" || grade === "A") return "good";
  if (grade === "B") return "info";
  if (grade === "C") return "warn";
  return "bad";
}

function renderAiReport(ai) {
  const grid = $("aiCardsGrid");
  if (!grid || !ai) return;

  const ob = $("aiOverallBadge");
  ob.textContent = `综合评级 ${ai.overall_grade || "--"} · ${ai.overall_score ?? "--"}/100`;
  ob.className = `badge ${gradeTone(ai.overall_grade)}`;

  // Real browser timezone & language check alongside server AI checks
  const browserTz = Intl.DateTimeFormat().resolvedOptions().timeZone || "未知";
  const browserLang = navigator.language || "未知";
  const ipTz = (state.overview && state.overview.latest_ip && state.overview.latest_ip.timezone) || "";
  const tzMatch = ipTz ? browserTz.toLowerCase() === ipTz.toLowerCase() : null;

  const stripItems = (ai.us_authenticity || []).map(
    (c) => `<span class="badge ${c.pass ? "good" : "bad"}">${c.pass ? "✓" : "✕"} ${esc(c.name)}: <strong class="mono">${esc(c.value)}</strong></span>`
  );
  stripItems.push(
    `<span class="badge ${tzMatch === true ? "good" : "warn"}" title="本机浏览器时区与语言">浏览器环境: ${esc(browserTz)} / ${esc(browserLang)}</span>`
  );
  $("aiUsAuthStrip").innerHTML = stripItems.join("");

  const oai = ai.openai || {};
  const cl = ai.claude || {};
  const gg = ai.google_ai || {};
  const ds = ai.dual_stack || {};
  const sent = oai.sentinel || {};
  const pow = sent.pow || {};

  const traceRows = (list) =>
    (list || [])
      .map(
        (t) => `
      <div class="ai-trace-row">
        <span class="mono">${esc(t.host)}</span>
        <span class="mono ${t.ok ? "cyan" : "rose"}">${t.ok ? `${esc(t.ip)} (${esc(t.loc)}/${esc(t.colo)})` : esc(t.error || "失败")}</span>
      </div>
    `
      )
      .join("");

  const powTone = pow.tier === "excellent" || pow.tier === "good" ? "emerald" : pow.tier === "warn" ? "amber" : pow.tier === "high_risk" ? "rose" : "";

  grid.innerHTML = `
    <!-- Card 1: ChatGPT / OpenAI -->
    <div class="ai-card grade-${esc(oai.grade || "D")}">
      <div class="ai-card-head">
        <div>
          <div class="ai-card-title">ChatGPT / OpenAI（防降智）</div>
          <div class="ai-card-sub mono">出口: ${esc(oai.exit_ip || "--")} · ${oai.same_ip ? "三域一致" : "出口分裂!"}</div>
        </div>
        <div class="grade-pill ${gradeTone(oai.grade)}">
          <span>${esc(oai.grade || "--")}</span>
          <small class="mono">${oai.score ?? "--"}</small>
        </div>
      </div>

      <div class="ai-highlight-box">
        <div style="font-size:0.71rem;color:var(--text-dim);">OpenAI Sentinel 防降智 PoW 难度</div>
        <div class="mono ${powTone}" style="font-weight:700;margin-top:3px;">${esc(pow.label || sent.error || "未获取")}</div>
        <div style="font-size:0.71rem;color:var(--text-muted);margin-top:3px;">
          免登录 Turnstile: ${sent.turnstile_required ? "需验证 (机房常见)" : "免验证"} · WARP: ${oai.warp ? "开启 (风险)" : "关闭"}
        </div>
      </div>

      <div class="ai-trace-list">${traceRows(oai.traces)}</div>
      <ul class="ai-notes">${(oai.notes || []).map((n) => `<li>${esc(n)}</li>`).join("")}</ul>
    </div>

    <!-- Card 2: Claude / Anthropic -->
    <div class="ai-card grade-${esc(cl.grade || "D")}">
      <div class="ai-card-head">
        <div>
          <div class="ai-card-title">Claude / Anthropic（防封号）</div>
          <div class="ai-card-sub mono">出口: ${esc(cl.exit_ip || "--")} · ${cl.same_ip ? "三域一致" : "出口分裂!"}</div>
        </div>
        <div class="grade-pill ${gradeTone(cl.grade)}">
          <span>${esc(cl.grade || "--")}</span>
          <small class="mono">${cl.score ?? "--"}</small>
        </div>
      </div>

      <div class="ai-highlight-box">
        <div style="font-size:0.71rem;color:var(--text-dim);">Claude 实际落地出口画像</div>
        <div class="mono ${cl.is_datacenter ? "cyan" : "emerald"}" style="font-weight:700;margin-top:3px;">
          ${cl.is_datacenter ? "机房 IP" : "非机房 ISP"} · Scamalytics ${cl.scamalytics_score ?? "--"}/100
        </div>
        <div style="font-size:0.71rem;color:var(--text-muted);margin-top:3px;">
          ${esc(cl.isp || "--")} · API: ${cl.api_ok ? "正常可达" : "异常"} · WARP: ${cl.warp ? "开启 (高危)" : "关闭"}
        </div>
      </div>

      <div class="ai-trace-list">${traceRows(cl.traces)}</div>
      <ul class="ai-notes">${(cl.notes || []).map((n) => `<li>${esc(n)}</li>`).join("")}</ul>
    </div>

    <!-- Card 3: Google / Antigravity / Gemini -->
    <div class="ai-card grade-${esc(gg.grade || "D")}">
      <div class="ai-card-head">
        <div>
          <div class="ai-card-title">Google / 反重力 / Gemini</div>
          <div class="ai-card-sub mono">Google 自研地理库与双栈审计</div>
        </div>
        <div class="grade-pill ${gradeTone(gg.grade)}">
          <span>${esc(gg.grade || "--")}</span>
          <small class="mono">${gg.score ?? "--"}</small>
        </div>
      </div>

      <div class="ai-highlight-box">
        <div style="font-size:0.71rem;color:var(--text-dim);">Google 官方条款归属（反重力核心依据）</div>
        <div class="mono ${gg.is_sent_to_cn ? "rose" : "emerald"}" style="font-weight:700;margin-top:3px;">
          ${esc(gg.country_version || "--")} (GL: ${esc(gg.youtube_gl || "--")})
        </div>
        <div style="font-size:0.71rem;color:var(--text-muted);margin-top:3px;">
          搜索验证码: ${gg.google_captcha ? "触发拦截" : "零验证码"} · Gemini: ${gg.gemini_ok ? "已解锁" : "受限"}
        </div>
      </div>

      <div class="ai-trace-list">
        <div class="ai-trace-row">
          <span>IPv4 出口</span>
          <span class="mono cyan">${esc(ds.ipv4 || "--")} ${ds.ipv4_country ? `(${esc(ds.ipv4_country)}/${esc(ds.ipv4_asn)})` : ""}</span>
        </div>
        <div class="ai-trace-row">
          <span>IPv6 出口</span>
          <span class="mono ${ds.consistent ? "emerald" : "rose"}">${ds.has_ipv6 ? `${esc(ds.ipv6_country || "--")}/${esc(ds.ipv6_asn || "--")} (${ds.consistent ? "一致" : "分裂"})` : "未启用"}</span>
        </div>
      </div>
      <ul class="ai-notes">${(gg.notes || []).map((n) => `<li>${esc(n)}</li>`).join("")}</ul>
    </div>
  `;

  $("aiTipsList").innerHTML = (ai.safety_tips || []).map((t) => `<li>${esc(t)}</li>`).join("");
  renderClaudeActual4db(ai);
}

/* ==================== GPT / Codex Downgrade & Real Model Monitor Renderer ==================== */

function fmtTokensShort(n) {
  const num = Number(n || 0);
  if (num >= 1_000_000) return `${(num / 1_000_000).toFixed(2)}M`;
  if (num >= 1_000) return `${(num / 1_000).toFixed(1)}K`;
  return String(num);
}

function renderGptDegradeReport(rep, historyItems) {
  if (rep) {
    const v = rep.verdict || {};
    const codex = rep.codex || {};
    const tone = v.overall_status === "good" ? "good" : v.overall_status === "bad" ? "bad" : "warn";

    const ob = $("gptDegradeOverallBadge");
    if (ob) {
      ob.textContent = `${v.overall_status === "good" ? "未降智" : v.overall_status === "bad" ? "疑似降智" : "留意余量"} · ${rep.health_score ?? "--"}/100`;
      ob.className = `badge ${tone}`;
    }

    const banner = $("gptVerdictBanner");
    if (banner) {
      banner.className = `verdict-banner ${tone}`;
      $("gptVerdictTitle").textContent = v.overall_title || "已更新 GPT / Codex 状态";
      $("gptVerdictDesc").textContent = `${v.overall_summary || ""}（最近监测: ${fmtTime(rep.ts, true)}）`;
    }

    // 4-Axis diagnostic cards
    const axes = v.axes || [];
    if ($("gptAxesGrid")) {
      $("gptAxesGrid").innerHTML = axes.length
        ? axes
            .map(
              (ax) => `
          <div class="gpt-axis-card ${esc(ax.status || "info")}">
            <div class="gpt-axis-top">
              <span>${esc(ax.name)}</span>
              <span class="badge ${esc(ax.status || "info")}">${esc(ax.badge)}</span>
            </div>
            <div class="gpt-axis-detail">${esc(ax.detail)}</div>
          </div>
        `
            )
            .join("")
        : '<div class="empty-cell" style="grid-column: 1 / -1;">暂无四维诊断结果</div>';
    }

    // Plan & Quota Gauges
    const rl = codex.rate_limits;
    const planEl = $("gptPlanBadge");
    if (planEl) {
      planEl.textContent = rl && rl.plan_type ? `套餐: ${String(rl.plan_type).toUpperCase()}` : codex.available ? "本地 Codex 已连接" : "仅网络层";
    }
    const quotaBox = $("gptQuotaBox");
    if (quotaBox) {
      if (rl) {
        const renderQuotaRow = (title, win) => {
          const pct = Number(win?.used_percent ?? 0);
          const barTone = win?.already_reset ? "good" : pct >= 95 ? "bad" : pct >= 80 ? "warn" : "good";
          const pctLabel = win?.already_reset ? `${pct}% (窗口已到期重置)` : `${pct}%`;
          return `
            <div class="quota-row">
              <div class="quota-top">
                <span>${esc(title)}</span>
                <span class="mono ${barTone === "good" ? "emerald" : barTone === "warn" ? "amber" : "rose"}">${esc(pctLabel)}</span>
              </div>
              <div class="progress-track">
                <div class="quota-fill ${barTone}" style="width: ${Math.min(100, Math.max(0, pct))}%"></div>
              </div>
              <div class="quota-meta">
                <span>${esc(win?.remaining_label || "--")}</span>
                <span class="mono">重置: ${win?.resets_at_iso ? fmtTime(win.resets_at_iso, true) : "--"}</span>
              </div>
            </div>
          `;
        };
        quotaBox.innerHTML =
          renderQuotaRow("5 小时滚动额度窗口", rl.primary_5h) +
          renderQuotaRow("每周 7 天总额度窗口", rl.secondary_7d) +
          `<div class="meta-footnote" style="margin-top:4px;">最近额度快照时间: <span class="mono">${fmtTime(rl.observed_at, true)}</span> · 触发限流标记: <span class="mono">${esc(rl.rate_limit_reached_type || "无 (null)")}</span></div>`;
      } else {
        quotaBox.innerHTML = `<div class="empty-cell">${esc(codex.reason || "暂未从本地 Codex 会话中捕获到额度快照")}</div>`;
      }
    }

    // Root-cause attributions
    const attrEl = $("gptAttributionList");
    if (attrEl) {
      const attrs = v.attributions || [];
      attrEl.innerHTML = attrs.length
        ? attrs
            .map(
              (a) => `
          <div class="gpt-attr-item ${esc(a.tone || "info")}">
            <div class="gpt-attr-title">${esc(a.title)}</div>
            <div class="gpt-attr-desc">${esc(a.detail)}</div>
          </div>
        `
            )
            .join("")
        : '<div class="empty-cell">近 7 天未检测到旧线程串模型或异常后台调用，所有调用均为默认配置模型。</div>';
    }

    // Configured default model badge
    if ($("gptCfgModelBadge")) {
      $("gptCfgModelBadge").textContent = codex.configured_model
        ? `默认: ${codex.configured_model} (${codex.configured_effort || "default"})`
        : "未读取到 config.toml";
    }

    // Daily model breakdown table
    const dailyBody = $("gptDailyModelsBody");
    if (dailyBody) {
      const roleLabels = {
        main_chat: ["good", "主对话"],
        background_guardian: ["info", "后台安全审计"],
        helper_agent: ["warn", "轻量工具/代理"],
      };
      const rows = [];
      for (const dayObj of [...(codex.daily_models || [])].reverse()) {
        for (const m of dayObj.models || []) {
          const [rTone, rLabel] = roleLabels[m.role] || ["", m.role];
          const tokTxt = m.tokens ? `${fmtTokensShort(m.tokens)} tok` : m.api_events ? `仅事件日志` : "--";
          const reaTxt = m.reasoning_pct != null ? ` · 思考 ${m.reasoning_pct}%` : "";
          const countTxt = m.sessions ? `${m.sessions} 会话${m.api_events ? ` / ${m.api_events} 调` : ""}` : `${m.api_events} 次调用`;
          rows.push(`
            <tr>
              <td class="mono">${esc(dayObj.day.slice(5))}</td>
              <td class="mono" style="font-weight:600;">${esc(m.model)}</td>
              <td><span class="badge ${rTone}">${esc(rLabel)}</span></td>
              <td class="mono">${esc(countTxt)}</td>
              <td class="mono">${esc(tokTxt + reaTxt)}</td>
            </tr>
          `);
        }
      }
      dailyBody.innerHTML = rows.length
        ? rows.slice(0, 24).join("")
        : '<tr><td colspan="5" class="empty-cell">近 7 天暂无本地 Codex 调用记录</td></tr>';
    }

    // Main-chat reasoning depth trend bars
    const reaBox = $("gptReasoningTrendBox");
    if (reaBox) {
      const rList = codex.reasoning_trend || [];
      reaBox.innerHTML = rList.length
        ? [...rList]
            .reverse()
            .slice(0, 8)
            .map((r) => {
              const pct = Number(r.reasoning_pct ?? 0);
              const toneCls = pct >= 22 ? "good" : pct >= 12 ? "warn" : "bad";
              return `
                <div class="reasoning-bar-row">
                  <span class="mono">${esc(r.day.slice(5))}</span>
                  <span class="mono cyan" style="overflow:hidden;text-overflow:ellipsis;">${esc(r.model)}</span>
                  <div class="bloat-track"><div class="quota-fill ${toneCls}" style="width:${Math.min(100, pct)}%"></div></div>
                  <span class="mono" style="text-align:right;font-weight:700;">${pct}% <small style="color:var(--text-dim)">(${r.turns}轮)</small></span>
                </div>
              `;
            })
            .join("")
        : '<div class="empty-cell">近 7 天暂无主对话思考 Token 记录</div>';
    }

    // Resumed old-model threads & reroute / 429 alerts
    const alertsBox = $("gptAlertsBox");
    if (alertsBox) {
      const items = [];
      for (const r of codex.reroute_events || []) {
        items.push(`
          <div class="gpt-attr-item bad">
            <div class="gpt-attr-title">⚠️ ${esc(r.type)} · 模型 <span class="mono">${esc(r.model)}</span></div>
            <div class="gpt-attr-desc mono">${fmtTime(r.ts, true)} · 来源 ${esc(r.source)}</div>
          </div>
        `);
      }
      for (const t of codex.resumed_old_model_threads || []) {
        items.push(`
          <div class="gpt-attr-item warn">
            <div class="gpt-attr-title">旧线程续聊继承 <span class="mono">${esc(t.model)}</span>（非默认 ${esc(t.configured_model)}）</div>
            <div class="gpt-attr-desc">线程 <span class="mono">${esc(t.thread_prefix)}…</span> 创建于 <span class="mono">${esc(t.created_day)}</span>，于 <span class="mono">${fmtTime(t.resumed_at, true)}</span> 恢复续聊（累计 ${fmtTokensShort(t.tokens_used)} tokens · ${esc(t.originator || "Codex")}）。</div>
          </div>
        `);
      }
      alertsBox.innerHTML = items.length
        ? items.join("")
        : '<div class="empty-cell">✓ 近 7 天未发现服务端模型回退（model_reroute）、HTTP 429 限流或旧线程串模型事件</div>';
    }
  }

  // Sentinel PoW historical table
  const powBody = $("gptPowHistoryBody");
  if (powBody && historyItems) {
    if (!historyItems.length) {
      powBody.innerHTML = '<tr><td colspan="5" class="empty-cell">暂无 PoW 历史记录</td></tr>';
    } else {
      const tierMap = {
        excellent: ["good", "极宽松 · 不降智"],
        good: ["good", "正常 · 低风险"],
        warn: ["warn", "偏紧"],
        high_risk: ["bad", "高危降智!"],
      };
      powBody.innerHTML = [...historyItems]
        .reverse()
        .slice(0, 12)
        .map((h) => {
          const [cls, lbl] = tierMap[h.pow_tier] || ["", h.pow_tier || "--"];
          return `
            <tr>
              <td class="mono">${fmtTime(h.ts, true)}</td>
              <td class="mono">${esc(h.exit_ip || "--")} ${h.cf_colo ? `(${esc(h.cf_colo)})` : ""}</td>
              <td class="mono">${h.pow_difficulty_hex ? `0x${esc(h.pow_difficulty_hex)}` : "--"}</td>
              <td class="mono">${h.pow_expected_hashes != null ? Math.round(h.pow_expected_hashes).toLocaleString() : "--"}</td>
              <td><span class="badge ${cls}">${esc(lbl)}</span></td>
            </tr>
          `;
        })
        .join("");
    }
  }
}

/* ==================== Antigravity Downgrade & Token/Cache Burn Monitor Renderer ==================== */

function renderAgyDegradeReport(rep, historyItems) {
  if (rep) {
    const v = rep.verdict || {};
    const agy = rep.agy || {};
    const tone = v.overall_status === "good" ? "good" : v.overall_status === "bad" ? "bad" : "warn";

    const ob = $("agyDegradeOverallBadge");
    if (ob) {
      ob.textContent = `${v.overall_status === "good" ? "满血透明" : v.overall_status === "bad" ? "发现异常" : "留意消耗/档位"} · ${rep.health_score ?? "--"}/100`;
      ob.className = `badge ${tone}`;
    }

    const banner = $("agyVerdictBanner");
    if (banner) {
      banner.className = `verdict-banner ${tone}`;
      $("agyVerdictTitle").textContent = v.overall_title || "已更新 Antigravity 监测状态";
      $("agyVerdictDesc").textContent = `${v.overall_summary || ""}（最近监测: ${fmtTime(rep.ts, true)}）`;
    }

    // 4-Axis diagnostic cards
    const axes = v.axes || [];
    if ($("agyAxesGrid")) {
      $("agyAxesGrid").innerHTML = axes.length
        ? axes
            .map(
              (ax) => `
          <div class="gpt-axis-card ${esc(ax.status || "info")}">
            <div class="gpt-axis-top">
              <span>${esc(ax.name)}</span>
              <span class="badge ${esc(ax.status || "info")}">${esc(ax.badge)}</span>
            </div>
            <div class="gpt-axis-detail">${esc(ax.detail)}</div>
          </div>
        `
            )
            .join("")
        : '<div class="empty-cell" style="grid-column: 1 / -1;">暂无四维诊断结果</div>';
    }

    // Rolling 5h / 24h / 7d / All-Time Official API USD & Token Ledger
    const wins = agy.windows || {};
    const w5 = wins["5h"] || {};
    const w24 = wins["24h"] || {};
    const w7 = wins["7d"] || {};
    const wAll = wins["all"] || {};

    if ($("agyCacheBadge")) {
      $("agyCacheBadge").textContent =
        wAll.cache_saved_usd > 0
          ? `缓存累计省 $${Number(wAll.cache_saved_usd).toFixed(1)}`
          : w5.cache_hit_pct != null
          ? `5h 命中 ${w5.cache_hit_pct}%`
          : agy.available
          ? "本地日志已连接"
          : "未发现日志";
    }

    const winBox = $("agyWindowsBox");
    if (winBox) {
      if (agy.available) {
        const renderWinCard = (label, w) => {
          const hitTone = w.cache_hit_pct == null ? "" : w.cache_hit_pct >= 88 ? "emerald" : w.cache_hit_pct >= 75 ? "amber" : "rose";
          const hasUsd = w.api_usd != null;
          const usdMain = hasUsd ? `$${Number(w.api_usd).toFixed(2)}` : "待刷新";
          const rebillTxt =
            w.cold_rebill_count > 0
              ? `<span class="rose">失血 ${w.cold_rebill_count} 次${w.cold_rebill_usd != null ? ` (-$${Number(w.cold_rebill_usd).toFixed(2)})` : ""}</span>`
              : `<span class="emerald">0 次缓存失血</span>`;
          return `
            <div class="agy-win-card">
              <div class="agy-win-top">
                <span class="agy-win-title">${esc(label)} · ${w.turns || 0} 轮</span>
                <span class="mono ${hitTone}" style="font-size:0.71rem;font-weight:700;">命中 ${w.cache_hit_pct != null ? `${w.cache_hit_pct}%` : "--"}</span>
              </div>
              <div class="agy-win-val mono cyan">${usdMain} <small style="font-size:0.68rem;font-weight:500;color:var(--text-muted);">${hasUsd ? "官方 API 等值" : "点击右上角刷新"}</small></div>
              <div class="agy-win-sub mono">
                总 Token: ${fmtTokensShort(w.total_tokens || ((w.uncached_input || 0) + (w.cache_read || 0) + (w.output_tokens || 0)))} (入 ${fmtTokensShort(w.uncached_input)} / 缓 ${fmtTokensShort(w.cache_read)} / 出 ${fmtTokensShort(w.output_tokens)})<br/>
                ${hasUsd ? `构成: 入$${Number(w.usd_uncached_in || 0).toFixed(2)} · 缓$${Number(w.usd_cache_read || 0).toFixed(2)} · 出$${Number(w.usd_output || 0).toFixed(2)}<br/>` : ""}
                ${rebillTxt}${hasUsd ? ` · 省 $${Number(w.cache_saved_usd || 0).toFixed(1)}` : ""}
              </div>
            </div>
          `;
        };
        winBox.innerHTML = `<div class="agy-win-grid">${renderWinCard("近 5 小时", w5)}${renderWinCard("近 24 小时", w24)}${renderWinCard("近 7 天", w7)}${renderWinCard("历史累计", wAll)}</div>`;
      } else {
        winBox.innerHTML = `<div class="empty-cell">${esc(agy.reason || "未读取到本机 Antigravity 日志")}</div>`;
      }
    }

    // Daily USD table
    const duBody = $("agyDailyUsdBody");
    if (duBody) {
      const duList = agy.daily_usd || [];
      duBody.innerHTML = duList.length
        ? [...duList]
            .reverse()
            .map(
              (d) => `
          <tr>
            <td class="mono">${esc(d.day)}</td>
            <td class="mono">${d.turns}</td>
            <td class="mono">${fmtTokensShort(d.total_tokens)}</td>
            <td class="mono cyan" style="font-weight:700;">$${Number(d.api_usd || 0).toFixed(2)}</td>
            <td class="mono emerald">省 $${Number(d.cache_saved_usd || 0).toFixed(1)}</td>
          </tr>
        `
            )
            .join("")
        : '<tr><td colspan="5" class="empty-cell">暂无每日账单</td></tr>';
    }

    // Pricing catalog reference table
    if (agy.pricing_catalog && $("agyPricingBody")) {
      renderAgyPricingCatalog(agy.pricing_catalog);
    }

    // Auto-sliced 5-hour blocks (shows exact Medium vs XHigh receipt per 5h block + 1-click backfill!)
    const blkBox = $("agyBlocks5hBox");
    if (blkBox) {
      const blocks = agy.session_blocks_5h || [];
      blkBox.innerHTML = blocks.length
        ? blocks
            .slice(0, 8)
            .map((b, i) => {
              const pills = (b.by_model_effort || [])
                .map((m) => {
                  const pCls =
                    m.effort === "xhigh"
                      ? "xhigh"
                      : m.effort === "medium" || m.effort === "low"
                      ? "medium"
                      : m.base_model.includes("hydrogen") || m.base_model.includes("flash")
                      ? "sub"
                      : "";
                  return `<span class="agy-pill mono ${pCls}">${esc(m.model)} · ${m.turns}轮 · $${Number(m.api_usd).toFixed(2)} (${m.share_pct}%)</span>`;
                })
                .join("");
              const actBadge = b.is_active
                ? `<span class="badge info">进行中 · 约 ${b.remaining_min_est}m 后满5h</span>`
                : `<span class="badge">已结束</span>`;
              const coldTxt = b.cold_rebill_usd > 0 ? ` · <span class="rose">失血 -$${Number(b.cold_rebill_usd).toFixed(2)}</span>` : "";
              return `
                <div class="agy-block-card ${b.is_active ? "active-blk" : ""}">
                  <div class="agy-block-top">
                    <div>
                      <strong class="mono">${fmtTime(b.start_ts, true)} → ${fmtTime(b.end_ts, false)}</strong>
                      ${actBadge}
                    </div>
                    <div style="display:flex;align-items:center;gap:6px;">
                      <span class="mono cyan" style="font-weight:800;font-size:0.88rem;">$${Number(b.api_usd || 0).toFixed(2)}</span>
                      <button class="btn btn-xs btn-secondary agy-blk-calib" data-blk-idx="${i}" type="button" title="补录本段 5h 结束时的云端剩余 %">补录 %</button>
                    </div>
                  </div>
                  <div style="font-size:0.72rem;color:var(--text-muted);" class="mono">
                    ${b.turns} 轮 · ${fmtTokensShort(b.total_tokens)} tok · 命中 ${b.cache_hit_pct ?? "--"}% · ${esc(b.tier_mix_label || "")}${coldTxt}
                  </div>
                  <div class="agy-receipt-pills">${pills}</div>
                </div>
              `;
            })
            .join("")
        : '<div class="empty-cell">暂无 5h 周期切片记录</div>';

      blkBox.querySelectorAll(".agy-blk-calib").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const blk = blocks[Number(btn.dataset.blkIdx)];
          if (!blk) return;
          const raw = window.prompt(
            `补录本段 5h 窗口（${fmtTime(blk.start_ts, true)} → ${fmtTime(blk.end_ts, false)}，实测 $${Number(blk.api_usd).toFixed(2)}）结束时右上角剩余的百分比（0~99）：`
          );
          if (raw === null || raw.trim() === "") return;
          const rem = Number(raw);
          if (!Number.isFinite(rem) || rem < 0 || rem >= 100) {
            showToast("请输入 0 到 99.9 之间的剩余百分比", "bad");
            return;
          }
          try {
            const res = await api("/api/agy/quota-calibration", {
              method: "POST",
              body: JSON.stringify({
                remaining_pct: rem,
                window_type: "5h",
                window_start_iso: blk.start_ts,
                observed_at_iso: blk.end_ts,
                note: `5h切片补录 (${blk.tier_mix_label || ""})`,
              }),
            });
            renderAgyCalibration(res);
            const snap = res.snapshot || {};
            showToast(`已补录本段！实测 $${snap.measured_usd} ÷ 用 ${snap.used_pct}% → 满额 $${snap.implied_full_usd ?? "--"}`, "good");
          } catch (err) {
            showToast(`补录失败: ${err.message}`, "bad");
          }
        });
      });
    }

    // Weekly blocks table
    const wkBody = $("agyWeeklyBlocksBody");
    if (wkBody) {
      const wks = agy.weekly_blocks || [];
      wkBody.innerHTML = wks.length
        ? wks
            .map(
              (w) => `
          <tr>
            <td class="mono" style="font-weight:700;">${esc(w.week)}</td>
            <td class="mono">${w.turns} 轮 / ${fmtTokensShort(w.total_tokens)}</td>
            <td class="mono cyan" style="font-weight:700;">$${Number(w.api_usd || 0).toFixed(2)}</td>
            <td class="mono">${esc(w.tier_mix_label || "--")}</td>
          </tr>
        `
            )
            .join("")
        : '<tr><td colspan="4" class="empty-cell">暂无周度统计</td></tr>';
    }

    // Attributions
    const attrEl = $("agyAttributionList");
    if (attrEl) {
      const attrs = v.attributions || [];
      attrEl.innerHTML = attrs.length
        ? attrs
            .map(
              (a) => `
          <div class="gpt-attr-item ${esc(a.tone || "info")}">
            <div class="gpt-attr-title">${esc(a.title)}</div>
            <div class="gpt-attr-desc">${esc(a.detail)}</div>
          </div>
        `
            )
            .join("")
        : '<div class="empty-cell">暂无归因说明</div>';
    }

    // Latest main model badge
    if ($("agyLatestModelBadge")) {
      $("agyLatestModelBadge").textContent = agy.latest_main_model
        ? `当前: ${agy.latest_main_model}`
        : "暂无主对话模型";
    }

    // Daily real model & tier table
    const dailyBody = $("agyDailyModelsBody");
    if (dailyBody) {
      const rows = [];
      for (const dayObj of [...(agy.daily_models || [])].reverse()) {
        for (const m of dayObj.models || []) {
          const isSub = m.role === "subagent";
          const rBadge = isSub ? '<span class="badge info">子代理</span>' : '<span class="badge good">主对话</span>';
          const thinkTxt = m.thinking_pct != null ? `${m.turns}轮 · ${m.thinking_pct}%` : `${m.turns}轮`;
          const usdTxt = m.api_usd != null ? `$${Number(m.api_usd).toFixed(2)}` : "--";
          const tokTxt = `${fmtTokensShort((m.uncached_input || 0) + (m.cache_read || 0) + (m.output_tokens || 0))}`;
          rows.push(`
            <tr>
              <td class="mono">${esc(dayObj.day.slice(5))}</td>
              <td class="mono" style="font-weight:600;">${esc(m.model)}</td>
              <td>${rBadge}</td>
              <td class="mono">${esc(thinkTxt)}</td>
              <td class="mono"><strong class="cyan">${usdTxt}</strong> <small style="color:var(--text-muted)">(${tokTxt})</small></td>
            </tr>
          `);
        }
      }
      dailyBody.innerHTML = rows.length
        ? rows.slice(0, 24).join("")
        : '<tr><td colspan="5" class="empty-cell">近 7 天暂无 Antigravity 模型调用记录</td></tr>';
    }

    // Cold cache-miss re-bills & heavy active sessions
    const coldBox = $("agyColdRebillsBox");
    if (coldBox) {
      const items = [];
      for (const h of agy.heavy_sessions || []) {
        items.push(`
          <div class="gpt-attr-item warn">
            <div class="gpt-attr-title">⚠️ 活跃超长会话 <span class="mono">${esc(h.conv_prefix)}…</span>（当前上下文 ${fmtTokensShort(h.context_tokens)} tok）</div>
            <div class="gpt-attr-desc">模型 <span class="mono">${esc(h.model)}</span> · 已运行 ${h.turns} 轮（压缩 ${h.checkpoints} 次）。若发生重启或切模型导致缓存失效，单轮将全额计费；建议及时 <span class="mono">/compact</span>。</div>
          </div>
        `);
      }
      for (const c of (agy.cold_rebills || []).slice(0, 8)) {
        const wUsd = c.wasted_usd != null ? ` · 约 $${Number(c.wasted_usd).toFixed(2)}` : "";
        items.push(`
          <div class="gpt-attr-item bad">
            <div class="gpt-attr-title">缓存失血重算 · 未缓存输入 <span class="mono">${fmtTokensShort(c.input_tokens)}${wUsd}</span>（cache_read = 0）</div>
            <div class="gpt-attr-desc mono">${fmtTime(c.ts, true)} · 会话 ${esc(c.conv_prefix)}… · 模型 ${esc(c.model)}</div>
          </div>
        `);
      }
      coldBox.innerHTML = items.length
        ? items.join("")
        : '<div class="empty-cell">✓ 近 7 天未检测到 ≥50K 大上下文缓存失血事件或超长会话风险</div>';
    }

    // Tier drops & 429/errors
    const dropBox = $("agyTierDropsBox");
    if (dropBox) {
      const items = [];
      for (const d of agy.tier_drops || []) {
        items.push(`
          <div class="gpt-attr-item warn">
            <div class="gpt-attr-title">思考档位回落 · <span class="mono">${esc(d.base_model)}</span>（${esc(d.from_effort)} → ${esc(d.to_effort)}）</div>
            <div class="gpt-attr-desc mono">${fmtTime(d.ts, true)} · 会话 ${esc(d.conv_prefix)}…</div>
          </div>
        `);
      }
      for (const e of (agy.error_events || []).slice(0, 8)) {
        items.push(`
          <div class="gpt-attr-item ${e.kind === "quota_or_429" ? "bad" : "info"}">
            <div class="gpt-attr-title">${e.kind === "quota_or_429" ? "⚠️ 限流 / 额度报错" : "会话错误事件"} · <span class="mono">${esc(e.status)}</span></div>
            <div class="gpt-attr-desc mono">${fmtTime(e.ts, true)} · 会话 ${esc(e.conv_prefix)}…</div>
          </div>
        `);
      }
      dropBox.innerHTML = items.length
        ? items.join("")
        : '<div class="empty-cell">✓ 近 7 天未发现同对话思考档位下降或 429 限流报错</div>';
    }
  }

  // Historical Antigravity check table
  const histBody = $("agyHistoryBody");
  if (histBody && historyItems) {
    if (!historyItems.length) {
      histBody.innerHTML = '<tr><td colspan="5" class="empty-cell">暂无 Antigravity 历史记录</td></tr>';
    } else {
      histBody.innerHTML = [...historyItems]
        .reverse()
        .slice(0, 12)
        .map((h) => {
          const hitTxt = h.cache_hit_5h_pct != null ? `${h.cache_hit_5h_pct}%` : "--";
          const burnTxt = h.burn_5h_weighted_m != null ? `${Number(h.burn_5h_weighted_m).toFixed(2)}M` : "--";
          const rbCls = h.cold_rebills_5h >= 2 ? "bad" : h.cold_rebills_5h === 1 ? "warn" : "good";
          return `
            <tr>
              <td class="mono">${fmtTime(h.ts, true)}</td>
              <td class="mono">${esc(h.google_country || "--")}</td>
              <td class="mono">${esc(h.latest_main_model || "--")}</td>
              <td class="mono">${hitTxt}</td>
              <td><span class="badge ${rbCls}">${h.cold_rebills_5h ?? 0} 次</span></td>
            </tr>
          `;
        })
        .join("");
    }
  }
}

function renderAgyPricingCatalog(catalog) {
  const body = $("agyPricingBody");
  if (!body || !catalog || !catalog.length) return;
  body.innerHTML = catalog
    .map(
      (r) => `
    <tr>
      <td style="font-weight:600;" title="${esc(r.note || "")}">${esc(r.model)}</td>
      <td class="mono">$${Number(r.input).toFixed(2)}</td>
      <td class="mono emerald">$${Number(r.cache_read).toFixed(3)}</td>
      <td class="mono">$${Number(r.output).toFixed(2)}</td>
    </tr>
  `
    )
    .join("");
}

function renderAgyCalibration(cal) {
  if (!cal) return;
  if (cal.dual_monitor) renderDualMonitor(cal.dual_monitor);
  if (cal.dual_revision != null) {
    if (cal.dual_revision < state.dualCalibrationSnapshot) return;
    state.dualCalibrationSnapshot = cal.dual_revision;
    state.dualCalibrationRevision = cal.calibration_revision;
  }
  if (cal.pricing_catalog) renderAgyPricingCatalog(cal.pricing_catalog);

  const sum = cal.summary || {};
  const badge = $("agyLuckyBadge");
  const sumBox = $("agyCalibSummary");
  const tierBox = $("agyTierCompareBox");
  const ivBox = $("agyIntervalsBox");
  const sh5 = sum.shrinkage_5h || {};
  const shW = sum.shrinkage_weekly || {};
  const primaryLucky = sum.avg_5h_full_usd ? sum.lucky_5h : sum.avg_weekly_full_usd ? sum.lucky_weekly : sum.lucky_5h;

  if (badge) {
    if (sh5.status === "shrunk" || shW.status === "shrunk") {
      badge.textContent = "⚠️ 疑似暗砍额度";
      badge.className = "badge bad";
    } else if (primaryLucky) {
      badge.textContent = primaryLucky.label || "待校准";
      badge.className = `badge ${primaryLucky.tone || "info"}`;
    }
  }

  if (sumBox) {
    if (sum.avg_5h_full_usd || sum.avg_weekly_full_usd) {
      const metrics = [];
      if (sum.avg_5h_full_usd) {
        metrics.push(
          `<span>5h 加权满额 ≈ <strong class="emerald">$${Number(sum.avg_5h_full_usd).toFixed(2)}</strong> <small style="color:var(--text-muted);font-weight:500;">(每 1% ≈ $${(sum.avg_5h_full_usd / 100).toFixed(3)} · ${sum.reliable_samples_5h || 0}/${sum.samples_5h || 0} 组高置信)</small></span>`
        );
      }
      if (sum.avg_weekly_full_usd) {
        metrics.push(
          `<span>周池加权满额 ≈ <strong class="cyan">$${Number(sum.avg_weekly_full_usd).toFixed(2)}</strong> <small style="color:var(--text-muted);font-weight:500;">(${sum.samples_weekly || 0} 组)</small></span>`
        );
      }
      const activeSh = sh5.samples >= 3 || !shW.samples ? sh5 : shW;
      const shTone = activeSh.tone || "info";
      sumBox.innerHTML = `
        <div class="agy-calib-result ${esc((primaryLucky && primaryLucky.tone) || "info")}">
          <div class="agy-calib-metrics mono">${metrics.join("")}</div>
          <div style="color:var(--text-secondary);">${esc((primaryLucky && primaryLucky.detail) || "")}</div>
        </div>
        <div class="agy-calib-result ${esc(shTone)}" style="margin-top:7px;">
          <div style="font-weight:700;margin-bottom:2px;">📉 防暗砍监测：${esc(activeSh.label || "采样积累中")}</div>
          <div style="color:var(--text-secondary);font-size:0.74rem;">${esc(activeSh.detail || "")}</div>
        </div>
      `;
    } else {
      sumBox.innerHTML =
        '<div class="empty-cell" style="padding:10px !important;">在同一个 5h 窗口内记前后两次剩余 %（如 100 → 45），或点击右侧历史 5h 切片上的「补录 %」，即可自动算真实满额并监测谷歌是否暗砍</div>';
    }
  }

  // Per-thinking-tier (XHigh vs Medium vs Mixed) USD/1% comparison
  if (tierBox) {
    const tiers = cal.by_tier_5h || [];
    if (tiers.length) {
      const labelMap = { xhigh: "XHigh 深度思考", high: "High 高思考", medium: "Medium 中等思考", mixed: "混合思考档位", "hydrogen/sub": "子代理主导" };
      tierBox.innerHTML = `
        <div class="subhead" style="margin-bottom:6px;">不同思考强度实测费率对照（看 XHigh vs Medium 扣额是否一致）</div>
        <div class="agy-tier-grid">
          ${tiers
            .map(
              (t) => `
            <div class="agy-tier-tile">
              <div style="font-weight:700;margin-bottom:2px;">${esc(labelMap[t.tier] || t.tier)}</div>
              <div class="mono cyan" style="font-size:0.9rem;font-weight:800;">满额 $${Number(t.weighted_full_usd || 0).toFixed(2)}</div>
              <div class="mono" style="color:var(--text-muted);font-size:0.7rem;">每 1% = $${Number(t.usd_per_pct || 0).toFixed(3)} · 累计 ${t.total_pct}% (${t.samples}组)</div>
            </div>
          `
            )
            .join("")}
        </div>
      `;
    } else {
      tierBox.innerHTML = "";
    }
  }

  // Transparent forensic intervals with exact model×effort receipts
  if (ivBox) {
    const ivs = cal.intervals || [];
    if (ivs.length) {
      const confMap = {
        high: ["good", "高置信 (Δ≥20%)"],
        medium: ["info", "中置信 (Δ≥10%)"],
        low: ["warn", "小样本波动 (Δ<10%)"],
      };
      ivBox.innerHTML =
        '<div class="subhead" style="margin-bottom:6px;">有效校准区间与真实模型×档位小票</div>' +
        ivs
          .slice(0, 6)
          .map((iv) => {
            const [cCls, cLbl] = confMap[iv.confidence] || ["", iv.confidence];
            const modeBadge = iv.mode === "diff" ? '<span class="badge good">双点差分</span>' : '<span class="badge info">单点回推</span>';
            const pills = (iv.by_model_effort || [])
              .slice(0, 4)
              .map((m) => `<span class="agy-pill mono">${esc(m.model)} ${m.turns}轮 $${Number(m.api_usd).toFixed(2)} (${m.share_pct}%)</span>`)
              .join("");
            return `
              <div class="agy-iv-card">
                <div class="agy-iv-top">
                  <div style="display:flex;align-items:center;gap:5px;flex-wrap:wrap;">
                    ${modeBadge}
                    <span class="badge ${cCls}">${esc(cLbl)}</span>
                    <span class="mono" style="color:var(--text-muted);">${fmtTime(iv.start_ts, true)} → ${fmtTime(iv.end_ts, false)}</span>
                  </div>
                  <div class="mono" style="font-weight:800;">
                    <span class="cyan">满额 $${Number(iv.implied_full_usd || 0).toFixed(2)}</span>
                    <small style="color:var(--text-muted);font-weight:500;"> ($${Number(iv.measured_usd).toFixed(2)} ÷ ${iv.delta_pct}%)</small>
                  </div>
                </div>
                <div class="mono" style="font-size:0.71rem;color:var(--text-muted);">
                  ${iv.window_type === "weekly" ? "周池" : "5h"} ${iv.start_pct}% → ${iv.end_pct}% · ${iv.measured_turns} 轮 (${fmtTokensShort(iv.measured_tokens)}) · ${esc(iv.tier_mix_label || "")}
                </div>
                <div class="agy-receipt-pills">${pills}</div>
              </div>
            `;
          })
          .join("");
    } else {
      ivBox.innerHTML = "";
    }
  }

  const hBody = $("agyCalibHistoryBody");
  if (hBody) {
    const items = cal.items || [];
    hBody.innerHTML = items.length
      ? items
          .slice(0, 15)
          .map(
            (s) => `
        <tr>
          <td class="mono">${fmtTime(s.ts, true)}</td>
          <td class="mono">${s.window_type === "weekly" ? "周" : "5h"} · 剩 ${s.remaining_pct}%</td>
          <td class="mono">${esc(s.tier_mix_label || "--")}</td>
          <td class="mono cyan" style="font-weight:700;">${s.implied_full_usd != null ? `$${Number(s.implied_full_usd).toFixed(2)}` : "起点快照"}</td>
          <td><button class="btn btn-xs btn-ghost agy-del-snap" data-snap-id="${s.id}" type="button">删除</button></td>
        </tr>
      `
          )
          .join("")
      : '<tr><td colspan="5" class="empty-cell">暂无校准快照</td></tr>';

    hBody.querySelectorAll(".agy-del-snap").forEach((btn) => {
      btn.addEventListener("click", async () => {
        try {
          const res = await api(`/api/agy/quota-calibration/${btn.dataset.snapId}`, { method: "DELETE" });
          renderAgyCalibration(res);
          showToast("已删除该校准快照", "info");
        } catch (err) {
          showToast(`删除失败: ${err.message}`, "bad");
        }
      });
    });
  }
}

async function previewAgyCalibration() {
  const remRaw = $("agyCalibRemPct")?.value;
  if (remRaw === "" || remRaw == null) {
    showToast("请先输入当前云端剩余百分比（0~100）", "bad");
    return;
  }
  const rem = Number(remRaw);
  if (!Number.isFinite(rem) || rem < 0 || rem > 100) {
    showToast("剩余百分比需在 0 到 100 之间", "bad");
    return;
  }
  const minsRaw = $("agyCalibMinsLeft")?.value;
  const minsVal = minsRaw !== "" && minsRaw != null ? Number(minsRaw) : null;
  const winType = $("agyCalibWindow")?.value || "5h";
  try {
    const res = await api("/api/agy/quota-calibration/preview", {
      method: "POST",
      body: JSON.stringify({ remaining_pct: rem, window_type: winType, minutes_to_reset: minsVal }),
    });
    const p = res.preview || {};
    const box = $("agyPreviewBox");
    if (box) {
      const pills = (p.by_model_effort || [])
        .map((m) => `<span class="agy-pill mono">${esc(m.model)} ${m.turns}轮 $${Number(m.api_usd).toFixed(2)} (${m.share_pct}%)</span>`)
        .join("");
      box.classList.remove("hidden");
      box.innerHTML = `
        <div class="agy-iv-card" style="border-left: 3px solid var(--cyan); margin-bottom: 0;">
          <div class="agy-iv-top">
            <span class="badge info">🔍 试算预览（未入库）</span>
            <span class="mono" style="font-weight:800;">
              <span class="cyan">单点推算满额 ${p.implied_full_usd != null ? `$${Number(p.implied_full_usd).toFixed(2)}` : "--"}</span>
              <small style="color:var(--text-muted);font-weight:500;"> ($${Number(p.measured_usd || 0).toFixed(2)} ÷ ${p.used_pct}%)</small>
            </span>
          </div>
          <div class="mono" style="font-size:0.71rem;color:var(--text-muted);">
            统计区间: ${fmtTime(p.window_start_ts, true)} → ${fmtTime(p.ts, false)} · ${p.measured_turns} 轮 (${fmtTokensShort(p.measured_tokens)}) · ${esc(p.tier_mix_label || "")}
          </div>
          <div class="agy-receipt-pills">${pills || '<span class="tag">该区间暂无本地消耗记录</span>'}</div>
        </div>
      `;
    }
  } catch (err) {
    showToast(`试算失败: ${err.message}`, "bad");
  }
}

async function submitAgyCalibration() {
  const remRaw = $("agyCalibRemPct")?.value;
  if (remRaw === "" || remRaw == null) {
    showToast("请先输入当前云端剩余百分比（0~100）", "bad");
    return;
  }
  const rem = Number(remRaw);
  if (!Number.isFinite(rem) || rem < 0 || rem > 100) {
    showToast("剩余百分比需在 0 到 100 之间", "bad");
    return;
  }
  const minsRaw = $("agyCalibMinsLeft")?.value;
  const minsVal = minsRaw !== "" && minsRaw != null ? Number(minsRaw) : null;
  const winType = $("agyCalibWindow")?.value || "5h";
  try {
    const res = await api("/api/agy/quota-calibration", {
      method: "POST",
      body: JSON.stringify({
        remaining_pct: rem,
        window_type: winType,
        minutes_to_reset: minsVal,
      }),
    });
    renderAgyCalibration(res);
    const snap = res.snapshot || {};
    const topIv = (res.intervals || [])[0];
    if (rem === 100) {
      showToast("已记下 100% 起点快照！用一阵子后再记一次剩余 % 即可触发精准双点差分", "good");
    } else if (topIv && topIv.mode === "diff") {
      showToast(`双点差分完成！Δ${topIv.delta_pct}% 实耗 $${topIv.measured_usd} (${topIv.tier_mix_label}) → 满额 $${topIv.implied_full_usd}`, "good");
    } else if (snap.implied_full_usd) {
      showToast(`已记录并换算！实测 $${snap.measured_usd} ÷ ${snap.used_pct}% → 满额 $${snap.implied_full_usd}`, "good");
    } else {
      showToast("已保存快照（待继续记录下一点形成差分区间）", "info");
    }
  } catch (err) {
    showToast(`记录失败: ${err.message}`, "bad");
  }
}

/* ==================== Unlock & Events Renderers ==================== */

function renderUnlock(unl) {
  if (!unl || !unl.items || !unl.items.length) return;
  const statusMap = {
    unlocked: ["good", "已解锁"],
    partial: ["info", "部分可用"],
    challenge: ["warn", "风控/送中"],
    blocked: ["bad", "未解锁"],
    error: ["", "检测失败"],
  };
  $("unlockGrid").innerHTML = unl.items
    .map((item) => {
      const [cls, txt] = statusMap[item.status] || ["", item.status];
      const msVal = Number(item.latency_ms);
      const durTxt = Number.isFinite(msVal)
        ? msVal >= 1000
          ? `${(msVal / 1000).toFixed(1)}s`
          : `${Math.round(msVal)} ms`
        : "--";
      return `
        <div class="unlock-card">
          <div class="unlock-top">
            <span class="unlock-name">${esc(item.name)}</span>
            <div style="display:flex;gap:5px;align-items:center;">
              ${item.region ? `<span class="tag mono">${esc(item.region)}</span>` : ""}
              <span class="badge ${cls}">${txt}</span>
            </div>
          </div>
          <div class="unlock-detail">${esc(item.detail || "")}</div>
          <div style="font-size:0.71rem;color:var(--text-dim)" class="mono" title="包含新建代理连接、重定向与完整网页内容下载耗时，非真实网络 RTT 延迟">${esc(item.category || "")} · 整页探测 ${durTxt}</div>
        </div>
      `;
    })
    .join("");
}

function renderEvents(events) {
  const list = events || [];
  $("eventsCountBadge").textContent = `${list.length} 条`;
  if (!list.length) {
    $("eventsList").innerHTML = '<div class="empty-cell">运行平稳，暂无异常事件记录</div>';
    return;
  }
  $("eventsList").innerHTML = list
    .map(
      (ev) => `
    <div class="event-row ${esc(ev.severity)}">
      <div class="event-top">
        <span>${esc(ev.title)}</span>
        <span class="event-time mono">${fmtTime(ev.ts, true)}</span>
      </div>
      <div class="event-msg">${esc(ev.message)}</div>
    </div>
  `
    )
    .join("");
}

/* ==================== Data Loading & SSE ==================== */

async function loadAllData() {
  const [ov, latHist, spdHist, ipHist, gptHist, agyHist, agyCal] = await Promise.all([
    api("/api/overview"),
    api(`/api/history/latency?hours=${state.historyHours}`),
    api("/api/history/speed?limit=20"),
    api("/api/history/ip?limit=20"),
    api("/api/history/gpt-degrade?hours=168&limit=60"),
    api("/api/history/agy-degrade?hours=168&limit=60"),
    api("/api/agy/quota-calibration"),
  ]);
  state.overview = ov;
  state.config = ov.config;
  state.latencyPoints = latHist.points || [];

  renderHeader(ov.config, ov.status);
  renderKpis();
  renderLatencyTargets(ov.latest_latency);
  renderHistoryStats(latHist.summary);
  drawLatencyChart(state.latencyPoints);
  renderSpeedtest(ov.latest_speed, spdHist.items);
  renderIpReport(ov.latest_ip, ipHist.items);
  renderDnsReport(ov.latest_dns);
  renderAiReport(ov.latest_ai);
  renderGptDegradeReport(ov.latest_gpt_degrade, gptHist.items);
  renderAgyDegradeReport(ov.latest_agy_degrade, agyHist.items);
  renderDualMonitor(ov.dual_monitor);
  renderResetSignals(ov.reset_signals);
  renderAgyCalibration(agyCal);
  renderUnlock(ov.latest_unlock);
  renderEvents(ov.events);
  updateOverviewAndNavDots();
}

async function refreshDualCalibration() {
  try {
    renderAgyCalibration(await api("/api/agy/quota-calibration"));
  } catch (err) {
    console.warn("额度校准刷新失败", err.message);
  }
}

async function refreshDualMonitor() {
  try {
    const summary = await api("/api/dual-monitor/summary");
    if (renderDualMonitor(summary) && state.dualCalibrationRevision !== summary.calibration_revision) {
      await refreshDualCalibration();
    }
  } catch (err) {
    console.warn("双端摘要刷新失败", err.message);
  }
}

async function syncDualMonitorNow(event) {
  const button = event.currentTarget;
  button.disabled = true;
  try {
    const summary = await api("/api/dual-monitor/sync", { method: "POST" });
    renderDualMonitor(summary);
    if (state.dualCalibrationRevision !== summary.calibration_revision) await refreshDualCalibration();
    showToast("双端账本已同步", "good");
  } catch (err) {
    showToast(`双端账本同步失败（${err.message}）`, "bad");
  } finally {
    button.disabled = false;
  }
}

function toggleDualAgyForm(open, message) {
  $("dualAgyQuotaForm").hidden = !open;
  $("btnDualAgyManual").setAttribute("aria-expanded", String(open));
  $("btnDualAgySyncQuota").setAttribute("aria-expanded", String(open));
  if (message) $("dualAgySyncHint").textContent = message;
  if (open) $("dualAgyRemaining").focus();
}

function quotaIdempotencyKey() {
  if (typeof crypto.randomUUID === "function") return crypto.randomUUID();
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), (byte) => byte.toString(16).padStart(2, "0")).join("");
}

async function syncDualAgyQuota(event) {
  const manual = event.type === "submit";
  if (manual) event.preventDefault();
  const form = $("dualAgyQuotaForm");
  const button = manual ? form.querySelector("[type=submit]") : event.currentTarget;
  if (button.disabled) return;

  const rawText = $("dualAgyUsageText").value.trim();
  const remaining = $("dualAgyRemaining").value;
  const minutes = $("dualAgyResetMinutes").value;
  const payload = { mode: manual ? "manual" : "auto", window_type: $("dualAgyWindow").value };
  if (manual) {
    if (!rawText && remaining === "") {
      $("dualAgySyncHint").textContent = "请填写剩余百分比或粘贴 /usage 读数。";
      $("dualAgyRemaining").focus();
      return;
    }
    if (rawText) payload.raw_text = rawText;
    else payload.remaining_pct = Number(remaining);
    if (minutes !== "") payload.minutes_to_reset = Number(minutes);
    payload.idempotency_key = quotaIdempotencyKey();
  }
  button.disabled = true;
  try {
    const result = await api("/api/dual-monitor/agy/sync-quota", { method: "POST", body: JSON.stringify(payload) });
    if (result.fallback_required) {
      toggleDualAgyForm(true, result.reason);
      return;
    }
    renderDualMonitor(result.summary);
    renderAgyCalibration(result.calibration);
    $("dualAgyRemaining").value = "";
    $("dualAgyResetMinutes").value = "";
    $("dualAgyUsageText").value = "";
    toggleDualAgyForm(false);
    showToast(result.synced_windows > 1 ? `Antigravity ${result.synced_windows} 个额度窗口已自动同步` : "Antigravity 额度锚点已同步", "good");
  } catch (err) {
    toggleDualAgyForm(true, "同步失败，请检查百分比、窗口和重置时间。");
    showToast(`额度同步失败（${err.message}）`, "bad");
  } finally {
    button.disabled = false;
  }
}

async function syncDualCodexQuota(event) {
  const button = event.currentTarget;
  if (button.disabled) return;
  button.disabled = true;
  try {
    const result = await api("/api/dual-monitor/codex/sync-quota", { method: "POST" });
    if (!result.ok) {
      showToast(result.reason || "暂未能读取 Codex 云端实时额度", "warn");
      return;
    }
    renderDualMonitor(result.summary);
    showToast("Codex 云端实时额度已同步（0 额度消耗）", "good");
  } catch (err) {
    showToast(`Codex 额度同步失败（${err.message}）`, "bad");
  } finally {
    button.disabled = false;
  }
}

/* ==================== Workspace Navigation, Theme & Overview Sync ==================== */

function applyTheme(theme) {
  const t = theme === "dark" ? "dark" : "light";
  document.documentElement.setAttribute("data-theme", t);
  try {
    localStorage.setItem("netpulse_theme", t);
  } catch (_) {}
  const btn = $("btnToggleTheme");
  if (btn) btn.textContent = t === "dark" ? "☀️ 浅色" : "🌙 暗色";
  if (state.latencyPoints && state.latencyPoints.length) {
    requestAnimationFrame(() => drawLatencyChart(state.latencyPoints));
  }
}

function initTheme() {
  let saved = "light";
  try {
    saved = localStorage.getItem("netpulse_theme") || "light";
  } catch (_) {}
  applyTheme(saved);
}

function switchAiSubTab(sub) {
  const valid = ["readiness", "gpt", "agy", "claude"];
  const target = valid.includes(sub) ? sub : "readiness";
  document.querySelectorAll("#aiSubTabBar .subtab-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.subtab === target);
  });
  document.querySelectorAll("#pane-ai .subtab-pane").forEach((p) => {
    p.classList.toggle("active", p.dataset.subpane === target);
  });
  state.activeAiSub = target;
}

function switchMainTab(tab, subTab) {
  const valid = ["overview", "ai", "network", "ip", "privacy"];
  const target = valid.includes(tab) ? tab : "overview";
  document.querySelectorAll("#mainTabBar .nav-tab").forEach((b) => {
    b.classList.toggle("active", b.dataset.tab === target);
  });
  document.querySelectorAll(".tab-pane").forEach((p) => {
    p.classList.toggle("active", p.dataset.pane === target);
  });
  state.activeTab = target;
  if (target === "ai" && subTab) {
    switchAiSubTab(subTab);
  }
  const hash = target === "ai" && state.activeAiSub ? `#ai/${state.activeAiSub}` : `#${target}`;
  if (location.hash !== hash) {
    history.replaceState(null, "", hash);
  }
  if (target === "network") {
    requestAnimationFrame(() => drawLatencyChart(state.latencyPoints));
  }
}

function initNavigation() {
  document.querySelectorAll("#mainTabBar .nav-tab").forEach((btn) => {
    btn.addEventListener("click", () => switchMainTab(btn.dataset.tab));
  });
  document.querySelectorAll("#aiSubTabBar .subtab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      switchAiSubTab(btn.dataset.subtab);
      history.replaceState(null, "", `#ai/${btn.dataset.subtab}`);
    });
  });
  document.querySelectorAll("[data-jump-tab]").forEach((el) => {
    el.addEventListener("click", () => {
      switchMainTab(el.dataset.jumpTab, el.dataset.jumpSub || null);
      window.scrollTo({ top: 0, behavior: "smooth" });
    });
  });

  const rawHash = (location.hash || "").replace(/^#/, "");
  if (rawHash) {
    const [t, s] = rawHash.split("/");
    switchMainTab(t, s);
  }
}

function setNavDot(id, tone) {
  const el = $(id);
  if (!el) return;
  el.className = tone ? `tab-dot ${tone}` : "tab-dot";
}

function updateOverviewAndNavDots() {
  const ov = state.overview || {};
  const gpt = ov.latest_gpt_degrade;
  const agy = ov.latest_agy_degrade;
  const ai = ov.latest_ai;
  const lat = ov.latest_latency;
  const ip = ov.latest_ip;
  const dns = ov.latest_dns;

  // 1. Overview GPT/Codex Card
  if (gpt) {
    const v = gpt.verdict || {};
    const codex = gpt.codex || {};
    const rl = codex.rate_limits || {};
    const w7 = (rl.secondary_7d || {}).used_percent;
    const tone = v.overall_status === "good" ? "good" : v.overall_status === "bad" ? "bad" : "warn";
    if ($("ovGptBadge")) {
      $("ovGptBadge").textContent = v.overall_status === "good" ? "未降智" : v.overall_status === "bad" ? "异常" : "留意余量";
      $("ovGptBadge").className = `badge ${tone}`;
    }
    if ($("ovGptMain")) {
      $("ovGptMain").textContent = `${codex.configured_model || "ChatGPT"} · 周额度 ${w7 != null ? `${w7}%` : "--"}`;
    }
    if ($("ovGptSub")) {
      $("ovGptSub").textContent = `PoW 0x${gpt.pow_difficulty_hex || "--"} · 思考占比 ${codex.avg_main_reasoning_pct ?? "--"}%`;
    }
  }

  // 2. Overview Antigravity Card
  if (agy) {
    const v = agy.verdict || {};
    const tone = v.overall_status === "good" ? "good" : v.overall_status === "bad" ? "bad" : "warn";
    if ($("ovAgyBadge")) {
      $("ovAgyBadge").textContent = v.overall_status === "good" ? "满血" : v.overall_status === "bad" ? "异常" : "留意消耗";
      $("ovAgyBadge").className = `badge ${tone}`;
    }
    if ($("ovAgyMain")) {
      $("ovAgyMain").textContent = `${agy.latest_main_model || "Antigravity"}`;
    }
    if ($("ovAgySub")) {
      const u5 = agy.burn_5h_usd != null ? `$${Number(agy.burn_5h_usd).toFixed(2)}` : "--";
      const uAll = agy.burn_all_usd != null ? `$${Number(agy.burn_all_usd).toFixed(2)}` : "--";
      $("ovAgySub").textContent = `${agy.google_country || "--"} · 5h ${u5} · 累计 ${uAll} · 失血 ${agy.cold_rebills_5h ?? 0} 次`;
    }
  }

  // 3. Overview Claude Card
  if (ai && ai.claude) {
    const cl = ai.claude;
    const tone = gradeTone(cl.grade);
    if ($("ovClaudeBadge")) {
      $("ovClaudeBadge").textContent = `评级 ${cl.grade || "--"} (${cl.score ?? "--"})`;
      $("ovClaudeBadge").className = `badge ${tone}`;
    }
    if ($("ovClaudeMain")) {
      $("ovClaudeMain").textContent = `${cl.exit_ip || "--"} · ${cl.same_ip ? "四域一致" : "出口分裂"}`;
    }
    if ($("ovClaudeSub")) {
      $("ovClaudeSub").textContent = `${cl.is_datacenter ? "机房 IP" : "非机房 ISP"} · Scamalytics ${cl.scamalytics_score ?? "--"}/100`;
    }
  }

  // 4. Nav Tab Live Status Dots
  const aiStatuses = [gpt?.verdict?.overall_status, agy?.verdict?.overall_status];
  setNavDot("dotAi", aiStatuses.includes("bad") ? "bad" : aiStatuses.includes("warn") ? "warn" : ai ? "good" : "");

  if (lat) {
    setNavDot("dotNetwork", lat.status === "down" ? "bad" : lat.status === "degraded" ? "warn" : "good");
  }
  if (ip) {
    const r = ip.fraud_risk_score;
    setNavDot("dotIp", r != null ? (r >= 60 ? "bad" : r >= 25 ? "warn" : "good") : "");
  }
  const hasLeak = Boolean((dns && dns.leaked) || (state.webrtcResult && state.webrtcResult.publicLeak));
  setNavDot("dotPrivacy", hasLeak ? "bad" : dns ? "good" : "");
}

async function refreshLatencyHistory() {
  const latHist = await api(`/api/history/latency?hours=${state.historyHours}`);
  state.latencyPoints = latHist.points || [];
  renderHistoryStats(latHist.summary);
  drawLatencyChart(state.latencyPoints);
}

function connectSSE() {
  if (state.sse) state.sse.close();
  const es = new EventSource("/api/stream");
  state.sse = es;

  es.onopen = () => {
    $("sseDot").classList.remove("offline");
    if (state.config) renderHeader(state.config, state.overview && state.overview.status);
    refreshDualMonitor();
    refreshCanaryStatus();
  };
  es.onerror = () => {
    $("sseDot").classList.add("offline");
    const dualBadge = $("dualBridgeRevBadge");
    dualBadge.textContent = state.dualSummary ? `数据桥离线 · Rev #${state.dualSummary.revision}` : "数据桥离线";
    dualBadge.className = "badge warn";
    const sub = $("proxyStatusLine");
    if (sub) sub.textContent = "本地后端已断开（请保持 start.bat 开启，或双击 start_bg.bat 无窗口后台运行）";
  };

  es.addEventListener("status", (e) => {
    const st = JSON.parse(e.data);
    state.canaryVersion += 1;
    if (state.overview) state.overview.status = st;
    renderHeader(state.config, st);
  });

  es.addEventListener("config_updated", (e) => {
    state.config = JSON.parse(e.data);
    renderHeader(state.config, state.overview && state.overview.status);
  });

  es.addEventListener("latency_update", async (e) => {
    const lat = JSON.parse(e.data);
    if (!state.overview) state.overview = {};
    state.overview.latest_latency = lat;
    renderLatencyTargets(lat);
    await refreshLatencyHistory();
    const ov = await api("/api/overview");
    state.overview.stats_24h = ov.stats_24h;
    renderKpis();
  });

  es.addEventListener("ip_update", async (e) => {
    const ip = JSON.parse(e.data);
    if (!state.overview) state.overview = {};
    state.overview.latest_ip = ip;
    const ipHist = await api("/api/history/ip?limit=20");
    renderIpReport(ip, ipHist.items);
    renderKpis();
  });

  es.addEventListener("dns_update", (e) => {
    const dns = JSON.parse(e.data);
    if (!state.overview) state.overview = {};
    state.overview.latest_dns = dns;
    renderDnsReport(dns);
    renderKpis();
  });

  es.addEventListener("unlock_update", (e) => {
    const unl = JSON.parse(e.data);
    if (!state.overview) state.overview = {};
    state.overview.latest_unlock = unl;
    renderUnlock(unl);
  });

  es.addEventListener("ai_update", (e) => {
    const ai = JSON.parse(e.data);
    if (!state.overview) state.overview = {};
    state.overview.latest_ai = ai;
    renderAiReport(ai);
    updateOverviewAndNavDots();
  });

  es.addEventListener("dual_monitor_update", async (e) => {
    try {
      const summary = JSON.parse(e.data);
      if (renderDualMonitor(summary) && state.dualCalibrationRevision !== summary.calibration_revision) {
        await refreshDualCalibration();
      }
    } catch (err) {
      console.warn("双端数据桥事件处理失败", err.message);
    }
  });

  es.addEventListener("canary_run_update", (e) => {
    try {
      handleCanaryUpdate(JSON.parse(e.data));
    } catch (err) {
      console.warn("盲考事件处理失败", err.message);
    }
  });

  es.addEventListener("reset_signals_update", (e) => {
    try {
      renderResetSignals(JSON.parse(e.data));
    } catch (err) {
      console.warn("重置风向事件处理失败", err.message);
    }
  });

  es.addEventListener("gpt_degrade_update", (e) => {
    refreshDualMonitor();
    refreshDualProbeReport(e, "gpt", renderGptDegradeReport);
  });

  es.addEventListener("agy_degrade_update", (e) => {
    refreshDualMonitor();
    refreshDualCalibration();
    refreshDualProbeReport(e, "agy", renderAgyDegradeReport);
  });

  es.addEventListener("speedtest_progress", (e) => {
    const p = JSON.parse(e.data);
    $("speedProgressBox").classList.remove("hidden");
    $("speedProgressMsg").textContent = p.message || "测速中...";
    $("speedProgressBar").style.width = `${p.pct || 0}%`;
    if (p.live_mbps != null) {
      $("speedProgressLive").textContent = `${p.live_mbps} Mbps`;
    } else if (p.unloaded_ms != null) {
      $("speedProgressLive").textContent = `空载 ${p.unloaded_ms} ms`;
    }
  });

  es.addEventListener("speedtest_complete", async (e) => {
    const spd = JSON.parse(e.data);
    $("speedProgressBox").classList.add("hidden");
    if (!state.overview) state.overview = {};
    state.overview.latest_speed = spd;
    const [spdHist, ov] = await Promise.all([api("/api/history/speed?limit=20"), api("/api/overview")]);
    state.overview.stats_24h = ov.stats_24h;
    renderSpeedtest(spd, spdHist.items);
    renderKpis();
    showToast(`测速完成：下行 ${spd.download_mbps} Mbps / 上行 ${spd.upload_mbps} Mbps`, "good");
  });

  es.addEventListener("event_created", async (e) => {
    const ev = JSON.parse(e.data);
    const res = await api("/api/events?limit=30");
    renderEvents(res.items);
    showToast(`${ev.title}：${ev.message}`, ev.severity === "critical" ? "bad" : "info");
  });
}

/* ==================== Settings Modal ==================== */

const clearedKeys = { scam: false, abuse: false, ipqs: false, ipinfo: false };

function openSettings(focusKeys = false) {
  const c = state.config;
  if (!c) return;
  clearedKeys.scam = false;
  clearedKeys.abuse = false;
  clearedKeys.ipqs = false;
  clearedKeys.ipinfo = false;

  $("cfgNodeName").value = c.node_name || "";
  $("cfgProxyMode").value = c.proxy_mode || "custom";
  $("cfgProxyUrl").value = c.proxy_url || "";
  $("cfgAutoMonitor").checked = Boolean(c.auto_monitor_enabled);
  $("cfgBgNetworkProbes").checked = Boolean(c.background_network_probes_enabled);
  $("cfgLatencyInterval").value = c.latency_interval_sec || 60;
  $("cfgIpInterval").value = c.ip_check_interval_sec || 300;
  $("cfgDnsInterval").value = c.dns_check_interval_sec || 900;
  $("cfgAutoSpeedtest").checked = Boolean(c.auto_speedtest_enabled);
  $("cfgSpeedIntervalMin").value = c.speedtest_interval_min || 360;
  $("cfgSchedSpeedPreset").value = c.scheduled_speedtest_preset || "light";

  $("cfgScamUser").value = c.scamalytics_username || "";
  $("cfgScamKey").value = "";
  $("cfgScamKey").placeholder = c.has_scamalytics_key ? "已配置官方 Key（留空保持不变）" : "API Key (留空用公开直查)";
  $("btnClearScam").classList.toggle("hidden", !c.has_scamalytics_key);

  $("cfgAbuseKey").value = "";
  $("cfgAbuseKey").placeholder = c.has_abuseipdb_key ? "已配置（留空保持不变）" : "留空表示不启用";
  $("btnClearAbuse").classList.toggle("hidden", !c.has_abuseipdb_key);

  $("cfgIpqsKey").value = "";
  $("cfgIpqsKey").placeholder = c.has_ipqs_key ? "已配置（留空保持不变）" : "留空表示不启用";
  $("btnClearIpqs").classList.toggle("hidden", !c.has_ipqs_key);

  $("cfgIpinfoToken").value = "";
  $("cfgIpinfoToken").placeholder = c.has_ipinfo_token ? "已配置（留空保持不变）" : "留空表示使用公开免费接口";
  $("btnClearIpinfo").classList.toggle("hidden", !c.has_ipinfo_token);

  toggleProxyUrlVisibility();
  $("settingsModal").classList.remove("hidden");
  if (focusKeys) {
    setTimeout(() => $("apiKeysSection")?.scrollIntoView({ behavior: "smooth", block: "start" }), 60);
  }
}

function toggleProxyUrlVisibility() {
  const mode = $("cfgProxyMode").value;
  $("cfgProxyUrlGroup").classList.toggle("hidden", mode !== "custom");
}

async function detectProxiesInModal() {
  const box = $("detectedProxiesBox");
  box.classList.remove("hidden");
  box.innerHTML = '<div class="empty-cell" style="padding:8px;">正在扫描本机代理端口...</div>';
  try {
    const res = await api("/api/detect-proxies");
    const items = res.discovered || [];
    if (!items.length && !(res.system_proxy && res.system_proxy.enabled)) {
      box.innerHTML = '<div class="field-hint">未扫描到常见本地代理端口；如果你使用 TUN 全局模式，请选择「直连 / TUN 全局模式」。</div>';
      return;
    }
    const chips = [];
    if (res.system_proxy && res.system_proxy.enabled) {
      chips.push(`
        <div class="proxy-chip" data-url="${esc(res.system_proxy.proxy_url)}">
          <span class="mono"><strong>${esc(res.system_proxy.proxy_url)}</strong></span>
          <span class="badge good">Windows 系统代理 · 点击选用</span>
        </div>
      `);
    }
    for (const p of items) {
      if (res.system_proxy && res.system_proxy.proxy_url === p.url) continue;
      chips.push(`
        <div class="proxy-chip" data-url="${esc(p.url)}">
          <span class="mono">${esc(p.url)} <small style="color:var(--text-muted)">(${esc(p.hint)})</small></span>
          <span class="badge info">点击选用</span>
        </div>
      `);
    }
    box.innerHTML = chips.join("");
    box.querySelectorAll(".proxy-chip").forEach((el) => {
      el.addEventListener("click", () => {
        $("cfgProxyMode").value = "custom";
        $("cfgProxyUrl").value = el.dataset.url;
        toggleProxyUrlVisibility();
        showToast(`已填入代理地址 ${el.dataset.url}`, "good");
      });
    });
  } catch (err) {
    box.innerHTML = `<div class="field-hint rose">扫描失败: ${esc(err.message)}</div>`;
  }
}

async function saveSettings() {
  const keyVal = (inputId, flag) => {
    const v = $(inputId).value.trim();
    if (v) return v;
    return clearedKeys[flag] ? "__CLEAR__" : "__KEEP__";
  };
  const payload = {
    node_name: $("cfgNodeName").value.trim() || "我的主力节点",
    proxy_mode: $("cfgProxyMode").value,
    proxy_url: $("cfgProxyUrl").value.trim(),
    auto_monitor_enabled: $("cfgAutoMonitor").checked,
    background_network_probes_enabled: $("cfgBgNetworkProbes").checked,
    latency_interval_sec: Number($("cfgLatencyInterval").value) || 60,
    ip_check_interval_sec: Number($("cfgIpInterval").value) || 300,
    dns_check_interval_sec: Number($("cfgDnsInterval").value) || 900,
    auto_speedtest_enabled: $("cfgAutoSpeedtest").checked,
    speedtest_interval_min: Number($("cfgSpeedIntervalMin").value) || 360,
    scheduled_speedtest_preset: $("cfgSchedSpeedPreset").value,
    scamalytics_username: clearedKeys.scam ? "" : $("cfgScamUser").value.trim(),
    scamalytics_api_key: keyVal("cfgScamKey", "scam"),
    abuseipdb_api_key: keyVal("cfgAbuseKey", "abuse"),
    ipqs_api_key: keyVal("cfgIpqsKey", "ipqs"),
    ipinfo_token: keyVal("cfgIpinfoToken", "ipinfo"),
  };
  try {
    state.config = await api("/api/config", { method: "PUT", body: JSON.stringify(payload) });
    renderHeader(state.config, state.overview && state.overview.status);
    $("settingsModal").classList.add("hidden");
    showToast("配置已保存", "good");
  } catch (err) {
    showToast(`保存失败: ${err.message}`, "bad");
  }
}

/* ==================== Event Listeners & Boot ==================== */

async function refreshDualProbeReport(event, provider, render) {
  try {
    const report = JSON.parse(event.data);
    const key = `latest_${provider}_degrade`;
    state.overview ??= {};
    state.overview[key] = report;
    updateOverviewAndNavDots();
    const history = await api(`/api/history/${provider}-degrade?hours=168&limit=60`);
    if (state.overview[key] === report) render(report, history.items);
  } catch (err) {
    console.warn("模型诊断刷新失败", err.message);
  }
}

function bindEvents() {
  $("kpiExitIp").addEventListener("click", () => {
    const ip = $("kpiExitIp").textContent.trim();
    if (ip && !ip.includes("--")) {
      navigator.clipboard?.writeText(ip).then(() => showToast(`已复制 IP: ${ip}`, "good"));
    }
  });

  $("btnFullAudit").addEventListener("click", async () => {
    showToast("正在并发执行全维度节点体检（延迟、IP纯净度、DNS泄露、解锁与WebRTC）...", "info");
    runBrowserWebRTCTest();
    try {
      await api("/api/run/full-audit", { method: "POST" });
      showToast("全维度体检已完成！", "good");
    } catch (err) {
      showToast(`体检失败: ${err.message}`, "bad");
    }
  });

  const runLatency = async () => {
    try {
      await api("/api/run/latency", { method: "POST" });
      showToast("延迟采样已更新", "good");
    } catch (err) {
      showToast(`延迟采样失败: ${err.message}`, "bad");
    }
  };
  $("btnRunLatency").addEventListener("click", runLatency);
  $("btnLatencyAgain").addEventListener("click", runLatency);

  $("btnRunIp").addEventListener("click", async () => {
    showToast("正在执行四大权威库 + DNSBL 黑名单体检...", "info");
    try {
      await api("/api/run/ip", { method: "POST" });
      showToast("IP 四库风控报告已更新", "good");
    } catch (err) {
      showToast(`IP 检测失败: ${err.message}`, "bad");
    }
  });

  $("btnCheckCustomIp").addEventListener("click", async () => {
    const rawIp = $("customTargetIp").value.trim();
    showToast(rawIp ? `正在四库查询指定 IP (${rawIp})...` : "正在四库查询当前代理出口 IP...", "info");
    try {
      await api("/api/run/ip", {
        method: "POST",
        body: JSON.stringify({ target_ip: rawIp || null }),
      });
      showToast("四库查询完成", "good");
    } catch (err) {
      showToast(`查询失败: ${err.message}`, "bad");
    }
  });
  $("btnOpenKeysQuick").addEventListener("click", () => openSettings(true));

  const bindClear = (btnId, inputId, flag, label) => {
    $(btnId).addEventListener("click", () => {
      clearedKeys[flag] = true;
      $(inputId).value = "";
      $(inputId).placeholder = "已标记清除，点击保存生效";
      if (flag === "scam") $("cfgScamUser").value = "";
      $(btnId).classList.add("hidden");
      showToast(`已标记清除 ${label}，保存后生效`, "info");
    });
  };
  bindClear("btnClearScam", "cfgScamKey", "scam", "Scamalytics Key");
  bindClear("btnClearAbuse", "cfgAbuseKey", "abuse", "AbuseIPDB Key");
  bindClear("btnClearIpqs", "cfgIpqsKey", "ipqs", "IPQS Key");
  bindClear("btnClearIpinfo", "cfgIpinfoToken", "ipinfo", "IPinfo Token");

  $("btnRunDns").addEventListener("click", async () => {
    showToast("正在运行双通道 DNS 泄露检测...", "info");
    try {
      await api("/api/run/dns", { method: "POST" });
      showToast("DNS 泄露检测已完成", "good");
    } catch (err) {
      showToast(`DNS 检测失败: ${err.message}`, "bad");
    }
  });

  $("btnRunUnlock").addEventListener("click", async () => {
    showToast("正在实测 AI 与流媒体解锁状态...", "info");
    try {
      await api("/api/run/unlock", { method: "POST" });
      showToast("解锁检测已完成", "good");
    } catch (err) {
      showToast(`解锁检测失败: ${err.message}`, "bad");
    }
  });

  $("btnRunAi").addEventListener("click", async () => {
    showToast("正在执行 ChatGPT 防降智、Claude 四域四库与 Google 官方归属实测...", "info");
    try {
      await api("/api/run/ai", { method: "POST" });
      showToast("AI 与 Claude 专项体检已完成！", "good");
    } catch (err) {
      showToast(`AI 体检失败: ${err.message}`, "bad");
    }
  });

  $("btnRunGptDegrade")?.addEventListener("click", async () => {
    showToast("正在监测 OpenAI Sentinel PoW、Codex 真实模型拆解与额度水位...", "info");
    try {
      await api("/api/run/gpt-degrade", { method: "POST" });
      await refreshDualMonitor();
      showToast("GPT / Codex 降智与模型监测已更新！", "good");
    } catch (err) {
      showToast(`GPT 监测失败: ${err.message}`, "bad");
    }
  });

  $("btnRunAgyDegrade")?.addEventListener("click", async () => {
    showToast("正在监测 Google 归属地、Antigravity 真实模型与 5h/24h 刀乐账本...", "info");
    try {
      await api("/api/run/agy-degrade", { method: "POST" });
      await Promise.all([refreshDualMonitor(), refreshDualCalibration()]);
      showToast("Antigravity 降智与刀乐账本已更新！", "good");
    } catch (err) {
      showToast(`Antigravity 监测失败: ${err.message}`, "bad");
    }
  });

  $("btnDualSyncNow").addEventListener("click", syncDualMonitorNow);
  $("btnDualResetSignals").addEventListener("click", (e) => refreshResetSignals("both", Boolean(e.shiftKey)));
  for (const boxId of ["dualAgyResetBox", "dualCodexResetBox"]) {
    $(boxId).addEventListener("click", (e) => {
      const btn = e.target.closest("[data-reset-refresh]");
      if (btn) refreshResetSignals(btn.dataset.resetRefresh, true);
    });
    $(boxId).addEventListener("submit", (e) => {
      const form = e.target.closest("[data-reset-paste-form]");
      if (!form) return;
      e.preventDefault();
      submitResetPaste(form.dataset.resetPasteForm, form.querySelector("textarea"));
    });
  }
  $("btnDualBothCanary").addEventListener("click", () => triggerDualCanary("both"));
  for (const provider of dualCanaryProviders) {
    const controls = dualCanaryControls[provider];
    $(controls.run).addEventListener("click", () => triggerDualCanary(provider));
    for (const [id, effort] of controls.calibration) {
      $(id).addEventListener("click", () => triggerDualCanary(provider, {run_kind: "calibration", effort}));
    }
  }
  $("btnDualAgySyncQuota").addEventListener("click", syncDualAgyQuota);
  $("btnDualCodexSyncQuota").addEventListener("click", syncDualCodexQuota);
  $("btnDualAgyManual").addEventListener("click", () => toggleDualAgyForm($("dualAgyQuotaForm").hidden));
  $("dualAgyQuotaForm").addEventListener("submit", syncDualAgyQuota);
  $("dualAgyWindow").addEventListener("change", (event) => {
    $("dualAgyResetMinutes").max = event.target.value === "weekly" ? "10080" : "300";
  });
  $("btnAgyPreview")?.addEventListener("click", () => previewAgyCalibration());
  $("btnAgyCalibrate")?.addEventListener("click", () => submitAgyCalibration());
  $("btnAgyClearSnaps")?.addEventListener("click", async () => {
    if (!window.confirm("确定清空所有已记录的 Antigravity 云端 % 快照吗？（不会删除你的历史 Token 消耗账本）")) return;
    try {
      const res = await api("/api/agy/quota-calibration", { method: "DELETE" });
      renderAgyCalibration(res);
      $("agyPreviewBox")?.classList.add("hidden");
      showToast(`已清空 ${res.removed || 0} 条历史快照`, "info");
    } catch (err) {
      showToast(`清空失败: ${err.message}`, "bad");
    }
  });

  $("btnRunWebRTC").addEventListener("click", () => runBrowserWebRTCTest());

  $("btnStartSpeed").addEventListener("click", async () => {
    try {
      const res = await api("/api/run/speedtest", {
        method: "POST",
        body: JSON.stringify({ preset: state.speedPreset }),
      });
      if (res.busy) {
        showToast("已有测速任务正在进行中", "info");
      } else {
        $("speedProgressBox").classList.remove("hidden");
        $("speedProgressMsg").textContent = "已启动 Cloudflare 多线程测速...";
        $("speedProgressBar").style.width = "3%";
      }
    } catch (err) {
      showToast(`启动测速失败: ${err.message}`, "bad");
    }
  });

  $("timeRangeGroup").querySelectorAll(".seg-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      $("timeRangeGroup").querySelectorAll(".seg-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.historyHours = Number(btn.dataset.hours) || 24;
      await refreshLatencyHistory();
    });
  });

  $("speedPresetGroup").querySelectorAll(".seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      $("speedPresetGroup").querySelectorAll(".seg-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.speedPreset = btn.dataset.preset;
    });
  });

  $("btnToggleTheme")?.addEventListener("click", () => {
    const cur = document.documentElement.getAttribute("data-theme") || "light";
    applyTheme(cur === "dark" ? "light" : "dark");
  });

  $("btnOpenSettings").addEventListener("click", () => openSettings(false));
  $("btnCloseSettings").addEventListener("click", () => $("settingsModal").classList.add("hidden"));
  $("btnCancelSettings").addEventListener("click", () => $("settingsModal").classList.add("hidden"));
  $("cfgProxyMode").addEventListener("change", toggleProxyUrlVisibility);
  $("btnDetectProxies").addEventListener("click", detectProxiesInModal);
  $("btnSaveSettings").addEventListener("click", saveSettings);

  window.addEventListener("resize", () => drawLatencyChart(state.latencyPoints));
}

async function boot() {
  initTheme();
  initNavigation();
  bindEvents();
  setInterval(updateDualCountdowns, 1000);
  bindChartHover();
  try {
    await loadAllData();
    connectSSE();
  } catch (err) {
    showToast(`初始化失败: ${err.message}`, "bad");
  }
}

document.addEventListener("DOMContentLoaded", boot);
