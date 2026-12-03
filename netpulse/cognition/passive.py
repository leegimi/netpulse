"""Compare recent user-turn behavior with a robust, local baseline."""

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Any, NamedTuple

from ..telemetry import as_utc, effort_id, model_id, number, token_count
from ..telemetry.tail import make_event_key
from . import EXCLUDED_FLAGS

_SIGNALS = {
    "tool_fail_retry": ("工具一次过", 1, 0.02),
    "edit_thrash": ("不反复改稿", 1, 0.02),
    "thinking_efficiency": ("思考扎实", -1, 0.02),
    "abnormal_abort_compact": ("不断线", 1, 0.02),
    "latency_stall": ("响应不卡", 1, 250.0),
}
_CORE = frozenset({"tool_fail_retry", "edit_thrash", "abnormal_abort_compact"})
_COVERAGE = 0.70
_BUCKETS = ("small", "medium", "large")


class _Metric(NamedTuple):
    value: float | None
    coverage: float
    weight: int


def _group(row: dict) -> tuple[str, str]:
    return model_id(row.get("model")), effort_id(row.get("effort"))


def select_passive_group(turn_records: list[dict], provider: str, now: datetime) -> tuple[str, str] | None:
    cutoff = now - timedelta(days=35)
    latest = None
    group = None
    for row in turn_records:
        if row.get("provider") != provider or row.get("role") != "main_chat":
            continue
        ended = as_utc(row.get("ended_at"))
        if ended is not None and cutoff <= ended <= now and (latest is None or ended >= latest):
            latest, group = ended, _group(row)
    return group


def passive_group_key(provider: str, model: str, effort: str) -> str:
    return make_event_key("cognition", provider, "main_chat", model, effort)


def _difficulty(turn: dict) -> str:
    context = turn.get("context_tokens", 0)
    if context < 30_000:
        return "small"
    return "medium" if context < 120_000 else "large"


def _blocks(turns: list[dict]):
    for offset in range(0, len(turns) - 9, 10):
        yield turns[offset:offset + 10]


def _total(turns: list[dict], field: str) -> int:
    return sum(turn.get(field) or 0 for turn in turns)


def _ratio(top: float, bottom: int) -> float | None:
    return top / bottom if bottom > 0 else None


def _metrics(turns: list[dict], provider: str) -> dict[str, _Metric]:
    count = len(turns)
    calls = _total(turns, "tool_calls_total")
    decidable = _total(turns, "tool_calls_decidable")
    tool_fail_retry = _total(turns, "tool_calls_failed") + _total(turns, "tool_retries")
    edit_turns = [turn for turn in turns if turn.get("edit_calls_total", 0) > 0]
    edits = _total(edit_turns, "edit_calls_total")
    edit_thrash = _total(edit_turns, "edit_repeat_3plus") + _total(edit_turns, "edit_rewrite_after_fail")
    if provider == "codex":
        observed_thinking = [turn for turn in turns if turn.get("billable_output_tokens", 0) > 0]
        thinking, output = _total(observed_thinking, "reasoning_tokens"), _total(observed_thinking, "billable_output_tokens")
    else:
        observed_thinking = [turn for turn in turns if turn.get("thinking_observable")]
        thinking = _total(observed_thinking, "thinking_chars")
        output = thinking + _total(observed_thinking, "visible_chars")
        output = max(1, output) if observed_thinking else 0
    lag_turns = [turn for turn in turns if turn.get("ttft_ms") is not None]
    lag = _first_response(lag_turns)
    # Each extra stall per observed turn contributes one second to the latency score.
    stalls = _total(lag_turns, "long_stall_count") / max(1, len(lag_turns))
    return {
        "tool_fail_retry": _Metric(_ratio(tool_fail_retry, decidable), decidable / calls if calls else 1.0, decidable),
        "edit_thrash": _Metric(_ratio(edit_thrash, edits), len(edit_turns) / max(1, count), edits),
        "thinking_efficiency": _Metric(_ratio(thinking, output), len(observed_thinking) / max(1, count), output),
        "abnormal_abort_compact": _Metric(
            _ratio(_total(turns, "abnormal_aborted") + _total(turns, "premature_compacted"), count), 1.0, count,
        ),
        "latency_stall": _Metric(lag + 1000 * stalls if lag is not None else None,
                                len(lag_turns) / max(1, count), len(lag_turns)),
    }


def _first_response(turns: list[dict]) -> float | None:
    samples = [turn["ttft_ms"] for turn in turns if turn.get("ttft_ms") is not None]
    return median(samples) if samples else None


def _session_count(turns: list[dict]) -> int:
    return len({turn["session_id"] for turn in turns if turn.get("session_id")})


def _by_difficulty(turns: list[dict]) -> dict[str, list[dict]]:
    buckets = defaultdict(list)
    for turn in turns:
        buckets[_difficulty(turn)].append(turn)
    return buckets


def _reference_stats(turns: list[dict], provider: str) -> dict:
    reference = {}
    population = _metrics(turns, provider)
    samples = [_metrics(block, provider) for block in _blocks(turns)]
    for name in _SIGNALS:
        values = [block[name].value for block in samples
                  if block[name].value is not None and block[name].coverage >= _COVERAGE]
        if values and population[name].coverage >= _COVERAGE:
            center = median(values)
            reference[name] = {"median": center, "mad": median(abs(value - center) for value in values),
                               "coverage": population[name].coverage}
    return reference


def _baseline(turns: list[dict], provider: str) -> dict:
    return {
        "turns": len(turns), "sessions": _session_count(turns),
        "references": {
            "all": _reference_stats(turns, provider),
            **{bucket: _reference_stats(rows, provider) for bucket, rows in _by_difficulty(turns).items()
               if len(rows) >= 15},
        },
    }


def sanitize_baseline(snapshot: dict) -> dict:
    """Persist only recognized dimensions and their numeric reference statistics."""
    references = {}
    source = snapshot.get("references")
    for scope, signals in (source.items() if isinstance(source, dict) else ()):
        if scope not in ("all", *_BUCKETS) or not isinstance(signals, dict):
            continue
        references[scope] = {}
        for name, stats in signals.items():
            if name not in _SIGNALS or not isinstance(stats, dict):
                continue
            center, mad, coverage = (number(stats.get(key)) for key in ("median", "mad", "coverage"))
            if center is not None and mad is not None and coverage is not None and mad >= 0 and 0 <= coverage <= 1:
                references[scope][name] = {"median": center, "mad": mad, "coverage": coverage}
    return {"turns": token_count(snapshot.get("turns")), "sessions": token_count(snapshot.get("sessions")),
            "references": references}


def _block_reference(name: str, block_buckets: dict[str, dict[str, _Metric]], references: dict) -> tuple:
    pooled = references.get("all", {}).get(name)
    comparable = []
    matched_weight = 0
    for bucket, metrics in block_buckets.items():
        weight = metrics[name].weight
        if not weight:
            continue
        matched = references.get(bucket, {}).get(name)
        stats = matched or pooled
        if stats is None:
            return None, None, False
        comparable.append((weight, stats["median"], stats["mad"]))
        if matched is not None:
            matched_weight += weight
    weight = sum(item[0] for item in comparable)
    if not weight:
        return None, None, False
    # Weight the reference for a mixed block by its actual observed denominators.
    return (sum(n * center for n, center, _ in comparable) / weight,
            sum(n * mad for n, _, mad in comparable) / weight, matched_weight == weight)


def _short_values(turns: list[dict], metrics: dict[str, _Metric]) -> dict[str, str]:
    def pct(value: float | None) -> str:
        return f"{100 * max(0.0, min(1.0, value)):.0f}%" if value is not None else "待采样"

    decidable = _total(turns, "tool_calls_decidable")
    first_pass = _ratio(decidable - _total(turns, "tool_calls_failed"), decidable)
    edit = metrics["edit_thrash"].value
    smooth = _ratio(sum(not any(turn.get(flag) for flag in ("abnormal_aborted", "premature_compacted"))
                        for turn in turns), len(turns))
    ttft = _first_response(turns)
    return {
        "tool_fail_retry": pct(first_pass),
        "edit_thrash": pct(1 - edit if edit is not None else None),
        "thinking_efficiency": pct(metrics["thinking_efficiency"].value),
        "abnormal_abort_compact": pct(smooth),
        "latency_stall": f"{ttft / 1000:.1f}秒" if ttft is not None else "待采样",
    }


def evaluate_passive_cognition(
    turn_records: list[dict], provider: str, now_utc: datetime | None = None, *, frozen_baseline: dict | None = None,
) -> dict[str, Any]:
    now = now_utc or datetime.now(timezone.utc)
    start, recent_start = now - timedelta(days=35), now - timedelta(days=7)
    group = select_passive_group(turn_records, provider, now)
    excluded = dict.fromkeys(EXCLUDED_FLAGS, 0)
    baseline, recent = [], []
    if group is not None:
        timed = []
        for row in turn_records:
            if row.get("provider") != provider or row.get("role") != "main_chat" or _group(row) != group:
                continue
            ended = as_utc(row.get("ended_at"))
            if ended is not None and start <= ended <= now:
                timed.append((ended, row))
        for ended, row in sorted(timed, key=lambda entry: entry[0]):
            flags = [name for name, field in EXCLUDED_FLAGS.items() if row.get(field)]
            if flags:
                for name in flags:
                    excluded[name] += 1
            else:
                (recent if ended >= recent_start else baseline).append(row)

    snapshot = frozen_baseline if frozen_baseline is not None else _baseline(baseline, provider)
    baseline_ready = snapshot["turns"] >= 80 and snapshot["sessions"] >= 10
    recent_sessions = _session_count(recent)
    recent_ready = len(recent) >= 30 and recent_sessions >= 3
    recent_metrics = _metrics(recent, provider)
    short = _short_values(recent, recent_metrics)
    references = snapshot["references"]
    signals = {
        name: {"id": name, "label": label, "short_value": short[name], "tone": "info",
               "coverage_pct": 100 * recent_metrics[name].coverage, "recent_value": recent_metrics[name].value,
               "baseline_median": references.get("all", {}).get(name, {}).get("median"),
               "latest_z": None, "latest_ewma": None, "breached_streak": 0}
        for name, (label, _, _) in _SIGNALS.items()
    }
    if provider == "codex":
        per_tool = [turn.get("reasoning_tokens", 0) / max(1, turn.get("success_tool_steps", 0))
                    for turn in recent if turn.get("billable_output_tokens", 0) > 0]
        signals["thinking_efficiency"]["reasoning_per_successful_tool_median"] = median(per_tool) if per_tool else None
    else:
        per_tool = [turn.get("thinking_chars", 0) / max(1, turn.get("success_tool_steps", 0))
                    for turn in recent if turn.get("thinking_observable")]
        signals["thinking_efficiency"]["thinking_chars_per_successful_tool_median"] = median(per_tool) if per_tool else None

    status = "insufficient_data" if group is None else "collecting"
    consecutive = 0
    difficulty_matched = False
    if baseline_ready and recent_ready:
        ewma = dict.fromkeys(_SIGNALS, 0.0)
        for block in _blocks(recent):
            block_metrics = _metrics(block, provider)
            strata = {key: _metrics(rows, provider) for key, rows in _by_difficulty(block).items()}
            breached = set()
            match = []
            for name, (_, direction, epsilon) in _SIGNALS.items():
                metric = block_metrics[name]
                signal = signals[name]
                signal.update(latest_z=None, latest_ewma=None, tone="info")
                center, mad, matched = _block_reference(name, strata, references)
                if (center is None or metric.value is None or metric.coverage < _COVERAGE
                        or recent_metrics[name].coverage < _COVERAGE):
                    signal["breached_streak"] = 0
                    continue
                match.append(matched)
                z = direction * (metric.value - center) / max(1.4826 * mad, epsilon)
                ewma[name] = 0.2 * z + 0.8 * ewma[name]
                over = z > 2.5 or ewma[name] > 2.5
                if over:
                    breached.add(name)
                signal.update(baseline_median=center, latest_z=z, latest_ewma=ewma[name],
                              breached_streak=signal["breached_streak"] + 1 if over else 0,
                              tone="warn" if over or ewma[name] > 1.8 else "good")
            difficulty_matched = bool(match) and all(match)
            consecutive = consecutive + 1 if len(breached) >= 2 and breached & _CORE else 0
        status = "watch" if any(signal["tone"] == "warn" for signal in signals.values()) else "healthy"
        if consecutive >= 3:
            status = "behavior_anomaly"
            for signal in signals.values():
                if signal["breached_streak"]:
                    signal["tone"] = "bad"

    frozen = frozen_baseline is not None or status == "behavior_anomaly"
    zmax = max((signal["latest_z"] for signal in signals.values() if signal["latest_z"] is not None), default=None)
    emax = max((signal["latest_ewma"] for signal in signals.values() if signal["latest_ewma"] is not None), default=None)
    coverage = " / ".join(f"{signal['coverage_pct']:.0f}%" for signal in signals.values())
    scores = "MAD z / EWMA 待采样" if zmax is None else f"最大 MAD z {zmax:.2f} / EWMA {emax:.2f}"
    frozen_text = "已冻结" if frozen else "滚动更新"
    expert = (f"基线 {snapshot['turns']}/80 轮 · {snapshot['sessions']}/10 会话，"
              f"近期 {len(recent)}/30 轮 · {recent_sessions}/3 会话 · {scores} · 覆盖率 {coverage} · {frozen_text}")
    model, effort = group or ("", "")
    return {
        "status": status, "baseline_frozen": frozen, "baseline_ready": baseline_ready, "recent_ready": recent_ready,
        "baseline_turns": snapshot["turns"], "baseline_sessions": snapshot["sessions"], "recent_turns": len(recent),
        "recent_sessions": recent_sessions, "model": model, "effort": effort, "difficulty_matched": difficulty_matched,
        "excluded_counts": excluded, "signals": list(signals.values()), "expert_summary": expert,
        "baseline_stats": snapshot,
    }
