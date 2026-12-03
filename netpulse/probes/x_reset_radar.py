"""Public X (Twitter) reset-signal radar for Antigravity and Codex leads.

Fetches public RSS feeds on manual user request only (never in unattended background loops),
retries across resilient mirrors to eliminate intermittent upstream 404s, parses reset timing
into Beijing time (UTC+8), translates English posts to Simplified Chinese via Google's public
translate endpoint (zero LLM token cost), and computes an explainable 0-100% reset probability.
"""

from __future__ import annotations

import asyncio
import html
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any

from ..config import MonitorConfig
from ..http_client import create_async_client
from ..telemetry import as_utc, iso_utc

CACHE_SCHEMA_VERSION = 2
CACHE_TTL_SEC = 600
RECENT_WINDOW_HOURS = 72.0
CONFIRMED_WINDOW_HOURS = 48.0
_BJT = timezone(timedelta(hours=8))
_DEFAULT_LEAD_TZ = timezone(timedelta(hours=-8))  # San Francisco (PST/PT)
_TZ_OFFSETS: dict[str, int] = {
    "PST": -8, "PT": -8, "PDT": -7,
    "MST": -7, "MT": -7, "MDT": -6,
    "CST": -6, "CDT": -5,
    "EST": -5, "ET": -5, "EDT": -4,
    "UTC": 0, "GMT": 0,
    "BJT": 8,
}

DEFAULT_PROVIDERS: dict[str, dict[str, Any]] = {
    "antigravity": {
        "provider": "antigravity",
        "label": "Antigravity / 反重力",
        "lead_name": "Varun Mohan",
        "handles": ["_mohansolo"],
    },
    "codex": {
        "provider": "codex",
        "label": "OpenAI Codex",
        "lead_name": "Tibo (Thibault Sottiaux)",
        "handles": ["thsottiaux"],
    },
}
DEFAULT_FEED_TEMPLATES: tuple[str, ...] = (
    "https://fxtwitter.com/{handle}/feed.xml",
    "https://fixupx.com/{handle}/feed.xml",
)
_USER_AGENTS: tuple[str, ...] = (
    "NetPulse/1.0 (+https://localhost)",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "curl/8.7.1",
)
_TRANSLATE_URL = "https://translate.googleapis.com/translate_a/single"

_BLOCKQUOTE_RE = re.compile(r"<blockquote\b[^>]*>.*?</blockquote>", re.I | re.S)
_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")
_HANDLE_RE = re.compile(r"^@?([A-Za-z0-9_]{1,30})$")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")

_NEGATED_RESET_RE = re.compile(
    r"\b(?:no|not|won'?t|will\s+not|aren'?t|isn'?t|never|without|don'?t\s+expect)\b"
    r"(?:\W+\w+){0,4}\W+(?:reset(?:ting|s)?|refresh(?:ing|ed)?|wipe(?:d|ing)?)\b",
    re.I,
)
_EXPLICIT_RESET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"\b(?:global\s+reset|banked\s+reset|quota\s+reset|limit(?:s)?\s+reset|usage\s+reset|"
            r"reset(?:ting|s)?\s+(?:again|tomorrow|today|tonight|everyone|all|gemini|codex|chatgpt|agy|antigravity|"
            r"quota|usage|rate\s+limit|limit|weekly)|"
            r"we\s+(?:will\s+|are\s+|just\s+)?reset(?:\s+again)?|"
            r"(?:limits?|quotas?|usage)\s+(?:have\s+been|were|are\s+being|will\s+be)\s+(?:reset|refreshed|restored|cleared|wiped))\b",
            re.I,
        ),
        "明确提及重置/刷新额度",
    ),
    (
        re.compile(r"(?:重置|刷新|清空|恢复)(?:全部|全局|所有|每周|5小时|5h|gemini|codex|反重力|agy)?(?:额度|配额|限额|用量)", re.I),
        "明确提及中文重置额度",
    ),
)
_UPCOMING_TIME_RE = re.compile(
    r"\b(?:tomorrow|tonight|later\s+today|by\s+eod|eod|end\s+of\s+day|in\s+\d+\s*(?:hours?|hrs?|mins?|minutes?)|"
    r"in\s+a\s+few\s+hours|next\s+few\s+hours|(?:around|at|by)\s+\d{1,2}(?::\d{2})?\s*(?:am|pm)|"
    r"this\s+(?:evening|afternoon|weekend|week)|soon|upcoming)\b"
    r"|(?:明天|今晚|稍后|即将|马上|待会|几小时后)",
    re.I,
)
_QUOTA_TOPIC_RE = re.compile(
    r"\b(?:quota|quotas|rate\s*limit(?:s|ed|ing)?|usage\s*limit(?:s)?|weekly\s*limit(?:s)?|"
    r"limit(?:s)?|cap|caps|allowance|credits?|billing|overcharg(?:ed|ing)|capacity)\b"
    r"|(?:额度|配额|限额|用量|计费|扣费|扩容)",
    re.I,
)
_STRONG_HINT_RE = re.compile(
    r"\b(?:bonus|extra\s+usage|free\s+usage|2x|double\s+limit|boost(?:ing|ed)?|increase(?:d|ing)?\s+limit|"
    r"holiday|thanksgiving|christmas|new\s+year|gift|treat|compensat(?:e|ion|ing)|make\s+it\s+up|"
    r"look(?:ing)?\s+into|work(?:ing)?\s+on\s+a\s+fix|fix(?:ed|ing)\s+.*?(?:billing|limit|quota|bug)|"
    r"propagate|propagating|we'?re\s+so\s+back)\b"
    r"|(?:补偿|福利|双倍|加量|修复|致歉|翻倍)",
    re.I,
)
_MEDIUM_EVENT_RE = re.compile(
    r"\b(?:outage|incident|degrad(?:ed|ation)|overloaded|downtime|disruption|"
    r"launch(?:ing|ed)?|shipp(?:ing|ed)|releas(?:e|ing|ed)|new\s+model|leaving\s+agy|"
    r"consolidat(?:e|ing)|upgrade|migration|major\s+update|stay\s+tuned|cooking|big\s+week)\b"
    r"|(?:故障|宕机|限流|发布|上线|升级|大更新|下线|整合)",
    re.I,
)

# Time extraction patterns
_CLOCK_TIME_RE = re.compile(
    r"\b(?:around|at|by)?\s*(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>am|pm)\s*"
    r"(?P<tz>PST|PDT|PT|EST|EDT|ET|MST|MDT|MT|CST|CDT|UTC|GMT|BJT)?\b",
    re.I,
)
_REL_HOURS_RE = re.compile(r"\bin\s+(?P<num>\d+(?:\.\d+)?)\s*(?P<unit>hours?|hrs?|h|minutes?|mins?|m)\b", re.I)
_TOMORROW_RE = re.compile(r"\btomorrow\b|明天", re.I)
_TONIGHT_RE = re.compile(r"\b(?:tonight|this\s+evening|later\s+today)\b|今晚|稍后", re.I)
_EOD_RE = re.compile(r"\b(?:by\s+eod|eod|end\s+of\s+(?:the\s+)?day)\b|今日结束前|当天结束前", re.I)
_FEW_HOURS_RE = re.compile(r"\b(?:in\s+a\s+few\s+hours|next\s+few\s+hours)\b|几小时内|几小时后", re.I)
_THIS_WEEK_RE = re.compile(r"\b(?:this\s+weekend|this\s+week|soon|upcoming)\b|本周末|本周|近期", re.I)


def _clean_html(raw: str) -> tuple[str, str]:
    """Return (main_text, quoted_text) stripped of HTML tags and entities."""
    if not raw:
        return "", ""
    quoted_parts = _BLOCKQUOTE_RE.findall(raw)
    main_raw = _BLOCKQUOTE_RE.sub(" ", raw)
    main_text = _SPACE_RE.sub(" ", html.unescape(_TAG_RE.sub(" ", main_raw))).strip()
    quoted_text = _SPACE_RE.sub(" ", html.unescape(_TAG_RE.sub(" ", " ".join(quoted_parts)))).strip()
    return main_text, quoted_text


def _parse_pub_date(raw: str | None) -> datetime | None:
    if not raw or not raw.strip():
        return None
    text = raw.strip()
    if (iso := as_utc(text)) is not None:
        return iso
    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _normalize_handle(handle: str) -> str:
    match = _HANDLE_RE.fullmatch((handle or "").strip())
    return match.group(1) if match else ""


def _is_authored_by(link: str, handle: str) -> bool:
    if not link or not handle:
        return True
    low = link.lower()
    target = handle.lower()
    return f"x.com/{target}/status/" in low or f"twitter.com/{target}/status/" in low


def parse_x_rss_feed(xml_text: str, handle: str, *, limit: int = 20) -> list[dict[str, Any]]:
    """Parse an RSS/Atom XML feed into normalized public post dictionaries."""
    clean_handle = _normalize_handle(handle)
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    posts: list[dict[str, Any]] = []
    for item in root.findall(".//item")[:limit]:
        title = _SPACE_RE.sub(" ", html.unescape(item.findtext("title") or "")).strip()
        desc_raw = item.findtext("description") or ""
        main_text, quoted_text = _clean_html(desc_raw)
        text = main_text or title
        if not text:
            continue
        link = (item.findtext("link") or item.findtext("guid") or "").strip()
        pub_dt = _parse_pub_date(item.findtext("pubDate"))
        is_original = _is_authored_by(link, clean_handle)
        posts.append(
            {
                "handle": clean_handle,
                "link": link,
                "published_at": iso_utc(pub_dt) if pub_dt else None,
                "text": text[:600],
                "quoted_text": quoted_text[:240],
                "is_original": is_original,
            }
        )
    posts.sort(key=lambda row: row.get("published_at") or "", reverse=True)
    return posts


def _format_age_zh(age_hours: float | None) -> str:
    if age_hours is None or age_hours < 0:
        return "时间未知"
    if age_hours < 1.0:
        return f"{max(1, round(age_hours * 60))} 分钟前"
    if age_hours < 48.0:
        return f"{age_hours:.1f} 小时前"
    return f"{age_hours / 24.0:.1f} 天前"


def _fmt_bjt(dt_utc: datetime) -> str:
    bjt = dt_utc.astimezone(_BJT)
    return f"{bjt.month}月{bjt.day}日 {bjt.strftime('%H:%M')}"


def _fmt_countdown_zh(target_utc: datetime, now_utc: datetime) -> str:
    diff_sec = (target_utc - now_utc).total_seconds()
    if diff_sec <= 0:
        passed_h = abs(diff_sec) / 3600.0
        if passed_h < 1.0:
            return "已到预计时间点"
        if passed_h < 48.0:
            return f"预计时间点已过 {passed_h:.1f} 小时"
        return f"预计时间点已过 {passed_h / 24.0:.1f} 天"
    mins = int(round(diff_sec / 60.0))
    hours, rem_m = divmod(mins, 60)
    if hours >= 24:
        days, rem_h = divmod(hours, 24)
        return f"距今约 {days} 天 {rem_h} 小时"
    if hours > 0:
        return f"距今约 {hours} 小时 {rem_m} 分" if rem_m else f"距今约 {hours} 小时"
    return f"距今约 {max(1, rem_m)} 分钟"


def extract_reset_timing(
    text: str,
    pub_dt: datetime | None,
    now_utc: datetime,
    signal_kind: str,
) -> dict[str, Any]:
    """Infer when the reset happens (in Beijing time UTC+8) from post text & publish timestamp."""
    if signal_kind == "denied":
        return {"reset_time_iso": None, "reset_time_label": "官方已明确说明暂不重置", "timing_kind": "denied"}

    anchor = pub_dt or now_utc
    has_tomorrow = bool(_TOMORROW_RE.search(text))
    has_tonight = bool(_TONIGHT_RE.search(text))
    has_eod = bool(_EOD_RE.search(text))

    # 1. Explicit clock time (e.g. "tomorrow around 4pm PST")
    if (m := _CLOCK_TIME_RE.search(text)) is not None:
        hour = int(m.group("hour"))
        minute = int(m.group("minute") or 0)
        ampm = m.group("ampm").lower()
        tz_code = (m.group("tz") or "PST").upper()
        if 1 <= hour <= 12 and 0 <= minute <= 59:
            hour24 = (hour % 12) + (12 if ampm == "pm" else 0)
            tz = timezone(timedelta(hours=_TZ_OFFSETS.get(tz_code, -8)))
            local_anchor = anchor.astimezone(tz)
            target_local = local_anchor.replace(hour=hour24, minute=minute, second=0, microsecond=0)
            if has_tomorrow:
                target_local = (local_anchor + timedelta(days=1)).replace(hour=hour24, minute=minute, second=0, microsecond=0)
            elif target_local <= local_anchor - timedelta(minutes=30):
                target_local = target_local + timedelta(days=1)
            target_utc = target_local.astimezone(timezone.utc)
            cd = _fmt_countdown_zh(target_utc, now_utc)
            return {
                "reset_time_iso": iso_utc(target_utc),
                "reset_time_label": f"预计北京时间 {_fmt_bjt(target_utc)}（{cd}）",
                "timing_kind": "exact",
            }

    # 2. Explicit relative duration (e.g. "in 2 hours")
    if (m := _REL_HOURS_RE.search(text)) is not None:
        num = float(m.group("num"))
        unit = m.group("unit").lower()
        delta = timedelta(hours=num) if unit.startswith("h") else timedelta(minutes=num)
        target_utc = anchor + delta
        cd = _fmt_countdown_zh(target_utc, now_utc)
        return {
            "reset_time_iso": iso_utc(target_utc),
            "reset_time_label": f"预计北京时间 {_fmt_bjt(target_utc)} 左右（{cd}）",
            "timing_kind": "relative",
        }

    # 3. "Tomorrow" + optional EOD (evaluated in US Pacific Time where leads post)
    if has_tomorrow:
        lead_day = anchor.astimezone(_DEFAULT_LEAD_TZ) + timedelta(days=1)
        eod_utc = lead_day.replace(hour=23, minute=59, second=0, microsecond=0).astimezone(timezone.utc)
        start_utc = lead_day.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
        cd = _fmt_countdown_zh(eod_utc, now_utc)
        if has_eod:
            return {
                "reset_time_iso": iso_utc(eod_utc),
                "reset_time_label": f"预计北京时间 {_fmt_bjt(eod_utc)} 前（美西次日 EOD · {cd}）",
                "timing_kind": "eod_window",
            }
        return {
            "reset_time_iso": iso_utc(eod_utc),
            "reset_time_label": f"预计北京时间 {_fmt_bjt(start_utc)} – {_fmt_bjt(eod_utc)}（美西次日 · {cd}）",
            "timing_kind": "day_window",
        }

    # 4. Same-day EOD / tonight
    if has_eod or has_tonight:
        lead_day = anchor.astimezone(_DEFAULT_LEAD_TZ)
        eod_utc = lead_day.replace(hour=23, minute=59, second=0, microsecond=0).astimezone(timezone.utc)
        if eod_utc <= anchor:
            eod_utc += timedelta(days=1)
        cd = _fmt_countdown_zh(eod_utc, now_utc)
        return {
            "reset_time_iso": iso_utc(eod_utc),
            "reset_time_label": f"预计北京时间 {_fmt_bjt(eod_utc)} 前（美西当日 EOD · {cd}）",
            "timing_kind": "eod_window",
        }

    # 5. "in a few hours"
    if _FEW_HOURS_RE.search(text):
        target_utc = anchor + timedelta(hours=4)
        cd = _fmt_countdown_zh(target_utc, now_utc)
        return {
            "reset_time_iso": iso_utc(target_utc),
            "reset_time_label": f"预计数小时内（北京时间 {_fmt_bjt(target_utc)} 左右 · {cd}）",
            "timing_kind": "relative",
        }

    # 6. Explicit reset already kicked off at publish time (e.g. "Resetting Gemini quota...")
    if signal_kind in ("confirmed_recent", "confirmed_upcoming", "recent_already_reset", "retweet_reset", "stale_reset"):
        if pub_dt is not None:
            return {
                "reset_time_iso": iso_utc(pub_dt),
                "reset_time_label": f"已于北京时间 {_fmt_bjt(pub_dt)} 官宣启动重置（未说明下一次时间）",
                "timing_kind": "executed",
            }
        return {"reset_time_iso": None, "reset_time_label": "已官宣正在/刚刚执行重置", "timing_kind": "executed"}

    if _THIS_WEEK_RE.search(text):
        return {"reset_time_iso": None, "reset_time_label": "帖文提及近期/本周内（未公布具体时刻）", "timing_kind": "vague"}

    return {"reset_time_iso": None, "reset_time_label": "未公布具体重置时间", "timing_kind": "unknown"}


def score_single_post(post: dict[str, Any], *, now_utc: datetime) -> dict[str, Any]:
    """Score one public post for quota-reset probability (0-100) with explicit reasons & timing."""
    text = (post.get("text") or "").strip()
    quoted = (post.get("quoted_text") or "").strip()
    is_original = bool(post.get("is_original", True))
    pub_dt = as_utc(post.get("published_at"))
    age_hours = (now_utc - pub_dt).total_seconds() / 3600.0 if pub_dt is not None else None
    if age_hours is not None and age_hours < 0:
        age_hours = 0.0

    reasons: list[str] = []
    explicit_hit = False
    negated = bool(_NEGATED_RESET_RE.search(text))
    upcoming = bool(_UPCOMING_TIME_RE.search(text))
    quota_hit = bool(_QUOTA_TOPIC_RE.search(text))
    strong_hit = bool(_STRONG_HINT_RE.search(text))
    medium_hit = bool(_MEDIUM_EVENT_RE.search(text))
    quoted_reset = any(pat.search(quoted) for pat, _ in _EXPLICIT_RESET_PATTERNS) if quoted else False

    for pat, label in _EXPLICIT_RESET_PATTERNS:
        if pat.search(text):
            explicit_hit = True
            reasons.append(label)
            break

    if negated:
        prob = 0
        kind = "denied"
        reasons = ["帖子明确否认或说明暂不重置"]
    elif explicit_hit and is_original:
        if age_hours is None or age_hours <= CONFIRMED_WINDOW_HOURS:
            prob = 100
            kind = "confirmed_upcoming" if (upcoming or (age_hours is not None and age_hours <= 6.0)) else "confirmed_recent"
            if upcoming:
                reasons.append("含明确即将重置时间词")
        elif age_hours <= 96.0:
            prob = 35
            kind = "recent_already_reset"
            reasons.append("2–4 天前已官宣重置，短期再次重置概率回落")
        else:
            prob = 10
            kind = "stale_reset"
            reasons.append("历史旧重置公告（超过 4 天）")
    elif explicit_hit and not is_original:
        if age_hours is None or age_hours <= CONFIRMED_WINDOW_HOURS:
            prob = 85
            kind = "retweet_reset"
            reasons.append("负责人转发了重置相关公告")
        else:
            prob = 15
            kind = "stale_reset"
    else:
        raw_prob = 5
        kind = "quiet"
        if quota_hit and strong_hit:
            raw_prob = 78 if upcoming else 70
            kind = "high_hint"
            reasons.extend(["提及额度/限额话题", "含补偿/修复/福利/即将落地暗示"])
        elif quota_hit:
            raw_prob = 52 if upcoming else 45
            kind = "quota_topic"
            reasons.append("提及额度/限额或容量调整")
        elif strong_hit and (medium_hit or quoted_reset):
            raw_prob = 62
            kind = "high_hint"
            reasons.append("强福利/回归/修复信号叠加版本或前贴重置语境")
        elif strong_hit:
            raw_prob = 42
            kind = "medium_hint"
            reasons.append("含福利/修复/补偿或强回归信号")
        elif medium_hit:
            raw_prob = 30
            kind = "medium_hint"
            reasons.append("涉及模型变更/上线/故障等常伴随重置事件")
        elif quoted_reset and is_original:
            raw_prob = 48
            kind = "quota_topic"
            reasons.append("引用了历史重置贴文并跟进说明")
        else:
            reasons.append("常规产品动态或日常交流，未提及重置")

        if not is_original and raw_prob > 10:
            raw_prob = round(raw_prob * 0.72)
            reasons.append("为转帖非本人首发，权重适度下调")

        if age_hours is not None:
            if age_hours > 120.0:
                raw_prob = min(raw_prob, 8)
                reasons.append("发帖超 5 天，时效衰减")
            elif age_hours > RECENT_WINDOW_HOURS:
                raw_prob = max(5, round(raw_prob * 0.45))
                reasons.append("发帖超 72 小时，时效衰减")
            elif age_hours > 36.0 and raw_prob >= 30:
                raw_prob = max(10, round(raw_prob * 0.8))

        prob = max(0, min(95, int(raw_prob)))

    timing = extract_reset_timing(text, pub_dt, now_utc, kind)
    return {
        "handle": post.get("handle") or "",
        "link": post.get("link") or "",
        "published_at": post.get("published_at"),
        "age_label": _format_age_zh(age_hours),
        "age_hours": round(age_hours, 2) if age_hours is not None else None,
        "is_original": is_original,
        "text": text[:280],
        "text_zh": (post.get("text_zh") or "").strip()[:320],
        "probability_pct": prob,
        "signal_kind": kind,
        "reasons": reasons,
        **timing,
    }


def _needs_zh_translation(text: str) -> bool:
    if not text or len(text.strip()) < 3:
        return False
    cjk_count = len(_CJK_RE.findall(text))
    return cjk_count < max(3, len(text) * 0.15)


async def _translate_text_zh(client, text: str) -> str:
    """Translate a short English X post to Simplified Chinese via Google public endpoint (0 LLM tokens)."""
    if not _needs_zh_translation(text):
        return ""
    try:
        resp = await client.get(
            _TRANSLATE_URL,
            params={"client": "gtx", "sl": "auto", "tl": "zh-CN", "dt": "t", "q": text[:360]},
            timeout=6.0,
        )
        if resp.status_code != 200:
            return ""
        payload = resp.json()
        if not isinstance(payload, list) or not payload or not isinstance(payload[0], list):
            return ""
        parts = [seg[0] for seg in payload[0] if isinstance(seg, list) and seg and isinstance(seg[0], str)]
        translated = _SPACE_RE.sub(" ", "".join(parts)).strip()
        return translated[:320] if translated and translated.lower() != text.strip().lower() else ""
    except Exception:
        return ""


def _build_headline(top: dict[str, Any], newest: dict[str, Any], prob: int) -> tuple[str, str, str]:
    snippet = (top.get("text_zh") or top.get("text") or "")[:110]
    if prob == 100:
        if top["signal_kind"] == "confirmed_upcoming":
            return "good", "🟢 100% 官宣重置", f"@{top['handle']}（{top['age_label']}）明确官宣重置：{snippet}"
        return "good", "🟢 100% 近期已官宣重置", f"@{top['handle']}（{top['age_label']}）已官宣重置：{snippet}"
    if prob >= 60:
        return "good", f"🔵 高概率 {prob}%", f"@{top['handle']}（{top['age_label']}）释放强重置信号：{snippet}"
    if prob >= 25:
        return "warn", f"🟡 中度风向 {prob}%", f"@{top['handle']}（{top['age_label']}）提及关联动态：{snippet}"
    if top["signal_kind"] == "denied":
        return "info", "⚪ 0% 官方明确暂不重置", f"@{top['handle']}（{top['age_label']}）明确说明暂不重置：{snippet}"
    return "info", f"⚪ 低概率 {prob}%", f"@{top['handle']} 近期无明确重置风向（最新发帖 {newest['age_label']}）。"


def evaluate_provider_posts(
    provider: str,
    posts: list[dict[str, Any]],
    *,
    now_utc: datetime | None = None,
    source_used: str = "",
    fetch_error: str = "",
    handles: list[str] | None = None,
) -> dict[str, Any]:
    """Aggregate scored posts into one provider-level reset probability report."""
    now = now_utc or datetime.now(timezone.utc)
    meta = DEFAULT_PROVIDERS.get(provider, {"provider": provider, "label": provider, "lead_name": "", "handles": []})
    tracked_handles = handles or list(meta["handles"])

    scored = [score_single_post(post, now_utc=now) for post in posts]
    if not scored:
        return {
            "provider": provider,
            "label": meta["label"],
            "lead_name": meta["lead_name"],
            "handles": tracked_handles,
            "status": "unavailable" if fetch_error else "empty",
            "tone": "warn" if fetch_error else "info",
            "probability_pct": None,
            "badge": "⚠️ 抓取暂不可用" if fetch_error else "⚪ 暂无贴文",
            "headline": fetch_error or "未抓到近期公开贴文，可使用「粘贴研判」即时分析。",
            "reset_time_iso": None,
            "reset_time_label": "暂无预计重置时间",
            "timing_kind": "unknown",
            "reasons": [fetch_error] if fetch_error else [],
            "top_post": None,
            "posts": [],
            "source": source_used,
            "refresh_warning": "",
            "checked_at": iso_utc(now),
        }

    newest_denial = next(
        (p for p in scored if p["signal_kind"] == "denied" and (p["age_hours"] is None or p["age_hours"] <= 24.0)),
        None,
    )
    if newest_denial is not None:
        top = newest_denial
        prob = 0
    else:
        top = max(
            scored,
            key=lambda p: (p["probability_pct"], p["is_original"], -(p["age_hours"] if p["age_hours"] is not None else 9999.0)),
        )
        prob = top["probability_pct"]

    tone, badge, headline = _build_headline(top, scored[0], prob)
    return {
        "provider": provider,
        "label": meta["label"],
        "lead_name": meta["lead_name"],
        "handles": tracked_handles,
        "status": "ok",
        "tone": tone,
        "probability_pct": prob,
        "badge": badge,
        "headline": headline,
        "reset_time_iso": top.get("reset_time_iso"),
        "reset_time_label": top.get("reset_time_label") or "未公布具体重置时间",
        "timing_kind": top.get("timing_kind") or "unknown",
        "reasons": top["reasons"],
        "top_post": top,
        "posts": scored[:6],
        "source": source_used,
        "refresh_warning": "",
        "checked_at": iso_utc(now),
    }


async def _fetch_handle_posts(
    client,
    handle: str,
    feed_templates: tuple[str, ...],
    *,
    max_rounds: int = 3,
    retry_delay_sec: float = 0.35,
) -> tuple[list[dict[str, Any]], str, str]:
    clean = _normalize_handle(handle)
    if not clean:
        return [], "", "无效的 X 账号名"
    errors: list[str] = []
    attempts = 0
    for round_idx in range(max(1, max_rounds)):
        ua = _USER_AGENTS[round_idx % len(_USER_AGENTS)]
        for template in feed_templates:
            if attempts > 0 and retry_delay_sec > 0:
                await asyncio.sleep(retry_delay_sec)
            attempts += 1
            url = template.format(handle=clean)
            try:
                resp = await client.get(url, headers={"User-Agent": ua, "Accept": "application/rss+xml, application/xml, */*"})
                if resp.status_code == 200 and resp.text:
                    posts = parse_x_rss_feed(resp.text, clean)
                    if posts:
                        return posts, url, ""
                    errors.append("RSS 空列表")
                else:
                    errors.append(f"HTTP {resp.status_code}")
            except Exception as exc:
                errors.append(type(exc).__name__)
    unique_errs = list(dict.fromkeys(errors))[:3]
    return [], "", f"抓取 @{clean} 公开源失败（重试 {attempts} 次：{', '.join(unique_errs)}）"


async def _attach_translations(client, report: dict[str, Any]) -> None:
    """Translate the displayed posts (top + recent 6) in parallel and rebuild Chinese headline."""
    if report.get("status") != "ok":
        return
    targets: list[dict[str, Any]] = []
    seen_texts: set[str] = set()
    for item in ([report.get("top_post")] if report.get("top_post") else []) + list(report.get("posts") or []):
        text = (item.get("text") or "").strip()
        if text and not item.get("text_zh") and text not in seen_texts and _needs_zh_translation(text):
            seen_texts.add(text)
            targets.append(item)
    if not targets:
        return
    translated_list = await asyncio.gather(*(_translate_text_zh(client, item["text"]) for item in targets))
    mapping = {item["text"]: zh for item, zh in zip(targets, translated_list) if zh}
    if not mapping:
        return
    for item in ([report.get("top_post")] if report.get("top_post") else []) + list(report.get("posts") or []):
        if item and item.get("text") in mapping:
            item["text_zh"] = mapping[item["text"]]
    if report.get("top_post") and report.get("posts"):
        tone, badge, headline = _build_headline(report["top_post"], report["posts"][0], int(report["probability_pct"] or 0))
        report.update(tone=tone, badge=badge, headline=headline)


async def fetch_reset_signals(
    config: MonitorConfig,
    *,
    providers: tuple[str, ...] = ("antigravity", "codex"),
    feed_templates: tuple[str, ...] = DEFAULT_FEED_TEMPLATES,
    now_utc: datetime | None = None,
    timeout_sec: float = 12.0,
    translate: bool = True,
) -> dict[str, Any]:
    """Fetch public X lead feeds on demand and return dual-provider reset probability report."""
    now = now_utc or datetime.now(timezone.utc)
    selected = tuple(p for p in providers if p in DEFAULT_PROVIDERS) or ("antigravity", "codex")
    results: dict[str, Any] = {}

    async with create_async_client(
        config,
        channel="proxy",
        timeout=timeout_sec,
        headers={"User-Agent": _USER_AGENTS[0]},
    ) as client:
        async def _check_one(provider: str) -> tuple[str, dict[str, Any]]:
            meta = DEFAULT_PROVIDERS[provider]
            handles = list(meta["handles"])
            all_posts: list[dict[str, Any]] = []
            sources: list[str] = []
            errors: list[str] = []
            for handle in handles:
                posts, src, err = await _fetch_handle_posts(client, handle, feed_templates)
                all_posts.extend(posts)
                if src:
                    sources.append(src)
                if err:
                    errors.append(err)
            report = evaluate_provider_posts(
                provider,
                all_posts,
                now_utc=now,
                source_used=", ".join(sources),
                fetch_error="; ".join(errors) if not all_posts and errors else "",
                handles=handles,
            )
            if translate and report.get("status") == "ok":
                await _attach_translations(client, report)
            return provider, report

        pairs = await asyncio.gather(*(_check_one(p) for p in selected))
        for provider, report in pairs:
            results[provider] = report

    return {
        "schema_version": CACHE_SCHEMA_VERSION,
        "checked_at": iso_utc(now),
        "cache_ttl_sec": CACHE_TTL_SEC,
        "cached": False,
        "providers": results,
    }


def analyze_pasted_post(
    provider: str,
    text: str,
    *,
    handle: str = "",
    published_at: str | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Score a user-pasted post offline with zero network calls."""
    now = now_utc or datetime.now(timezone.utc)
    meta = DEFAULT_PROVIDERS.get(provider, DEFAULT_PROVIDERS["codex"])
    clean_handle = _normalize_handle(handle) or meta["handles"][0]
    post = {
        "handle": clean_handle,
        "link": "",
        "published_at": published_at or iso_utc(now),
        "text": text.strip()[:1200],
        "quoted_text": "",
        "is_original": True,
    }
    return evaluate_provider_posts(
        provider,
        [post],
        now_utc=now,
        source_used="manual_paste",
        handles=[clean_handle],
    )
