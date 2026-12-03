"""Incremental Codex usage and native rate-limit observations."""

import json
import tomllib
from pathlib import Path
from typing import Any

from ..cognition import (
    EXCLUDED_FLAGS, Turn, call_hash, compacted_early, context_size, json_row,
    outcome_exclusion, remember_context, replay_lines,
)
from ..quota.pricing import compute_codex_cost
from . import as_utc, effort_id, iso_utc, model_id, number, token_count
from .tail import event_file_id, make_event_key, read_incremental_jsonl_lines

_COUNTERS = {
    "input": "input_tokens",
    "cached": "cached_input_tokens",
    "out": "output_tokens",
    "rea": "reasoning_output_tokens",
    "written": "cache_write_input_tokens",
}
_PLANS = frozenset({"free", "go", "plus", "pro", "pro_100", "pro_200", "pro_500", "team",
                    "business", "enterprise", "edu", "api", "unknown"})
_REACHED = frozenset({"primary", "secondary", "primary_limit", "secondary_limit", "credits",
                      "individual_limit", "spend_control", "rate_limit", "usage_limit"})
_BOUNDARIES = frozenset({"task_started", "turn_context", "user_message"})
_TOOL_CALLS = frozenset({"function_call", "custom_tool_call"})
_TOOL_RESULTS = frozenset({"function_call_output", "custom_tool_call_output"})
_GENERATION_ITEMS = frozenset({"agent_message", "agent_reasoning", "reasoning", "token_count", *_TOOL_CALLS})


def read_codex_config(base: Path) -> dict[str, str]:
    try:
        with (base / "config.toml").open("rb") as stream:
            config = tomllib.load(stream)
    except (OSError, ValueError):
        config = {}
    return {
        "configured_model": model_id(config.get("model"), ""),
        "configured_effort": effort_id(config.get("model_reasoning_effort")),
    }


def is_chatgpt_login(base: Path) -> bool:
    try:
        with (base / "auth.json").open(encoding="utf-8-sig") as stream:
            auth = json.load(stream)
    except (OSError, ValueError, RecursionError):
        return True
    if not isinstance(auth, dict):
        return True
    tokens = auth.get("tokens")
    has_chatgpt = isinstance(tokens, dict) and any(
        tokens.get(key) for key in ("access_token", "refresh_token", "id_token")
    )
    return not auth.get("OPENAI_API_KEY") or bool(has_chatgpt)


def classify_source_role(source: Any, model: str) -> str:
    raw = json.dumps(source, ensure_ascii=False) if isinstance(source, (dict, list)) else str(source or "")
    raw = raw.lower()
    model = model.lower()
    if "guardian" in raw or "auto-review" in model:
        return "background_guardian"
    if "subagent" in raw or raw == "helper_agent" or "luna" in model or "computer" in raw:
        return "helper_agent"
    return "main_chat"


def update_codex_context(state: dict[str, Any], event_type: str, payload: dict[str, Any]) -> None:
    if event_type == "session_meta" and "source" in payload:
        state["meta_source"] = classify_source_role(payload["source"], "")
    model = model_id(payload.get("model"), "")
    if model:
        state["cur_model"] = model
    eff = effort_id(payload.get("effort"))
    mode = payload.get("collaboration_mode")
    settings = mode.get("settings") if isinstance(mode, dict) else None
    if not eff and isinstance(settings, dict):
        eff = effort_id(settings.get("reasoning_effort"))
    if eff:
        state["cur_effort"] = eff


def _counts(usage: Any) -> dict[str, int]:
    if not isinstance(usage, dict):
        return {}
    return {name: token_count(usage[field]) for name, field in _COUNTERS.items() if field in usage}


def consume_codex_usage(info: Any, state: dict[str, Any], chatgpt_login: bool) -> dict[str, Any] | None:
    if not isinstance(info, dict):
        return None
    total = _counts(info.get("total_token_usage"))
    last = _counts(info.get("last_token_usage"))
    if not total and not any(last.values()):
        return None

    previous = {name: state.get(f"prev_tot_{name}", 0) for name in _COUNTERS}
    reset = state.pop("pending_segment_reset", False) or any(
        total[name] < previous[name] for name in ("input", "cached", "out", "rea") if name in total
    )
    if reset:
        state["segment_index"] = state.get("segment_index", 0) + 1
        previous = dict.fromkeys(_COUNTERS, 0)
    if reset or not total:
        deltas = last if any(last.values()) else total
    else:
        deltas = {name: max(0, value - previous[name]) for name, value in total.items()}

    for name in _COUNTERS:
        state[f"prev_tot_{name}"] = total.get(name, previous[name] + deltas.get(name, 0))
    if not any(deltas.get(name, 0) for name in ("input", "cached", "out", "rea")):
        return None

    raw_input = deltas.get("input", 0)
    cached = deltas.get("cached", 0)
    reasoning = deltas.get("rea", 0)
    output = deltas.get("out", 0)
    if info.get("last_usage_includes_reasoning") is False:
        output += reasoning
    uncached = max(0, raw_input - cached)
    model = state.get("cur_model", "unknown")
    role = classify_source_role(state.get("meta_source"), model)
    billable = "auto-review" not in model and not (role == "background_guardian" and chatgpt_login)
    costs = compute_codex_cost(model, uncached, cached, output, request_total_input=raw_input, is_billable=billable)
    return {
        "provider": "codex", "model": model, "base_model": model, "role": role,
        "effort": state.get("cur_effort", ""), "is_billable": billable,
        "uncached_input": uncached, "cached_input": cached, "output_tokens": output,
        "reasoning_tokens": reasoning, **costs,
        "meta": {
            "cache_write_input_tokens": deltas.get("written", 0),
            "pricing_known": costs["pricing_known"], "long_context_applied": costs["long_context_applied"],
        },
    }


def codex_rate_observations(rl: dict[str, Any], observed: str, key: str, file_id: str, start: int) -> list[dict[str, Any]]:
    limit = rl.get("limit_id")
    if not isinstance(limit, str) or not limit:
        limit = "codex"
    elif limit != "codex":
        limit = model_id(limit, make_event_key("codex_limit", limit))
    plan = rl.get("plan_type")
    reached = rl.get("rate_limit_reached_type")
    reached_type = reached if isinstance(reached, str) and reached in _REACHED else "unknown" if reached else ""
    credits = rl.get("credits")
    meta = {}
    if isinstance(credits, dict):
        for name in ("has_credits", "unlimited"):
            if isinstance(credits.get(name), bool):
                meta[name] = credits[name]
        balance = credits.get("balance")
        if isinstance(balance, str):
            try:
                balance = float(balance)
            except ValueError:
                balance = None
        if number(balance) is not None:
            meta["credit_balance"] = float(balance)
    observations = []
    for name, default_minutes in (("primary", 300), ("secondary", 10080)):
        window = rl.get(name)
        if not isinstance(window, dict):
            continue
        minutes = token_count(window.get("window_minutes")) or default_minutes
        window_type = {300: "5h", 10080: "weekly"}.get(minutes, "other")
        used = number(window.get("used_percent"))
        if used is None or not 0 <= used <= 100:
            continue
        reset = as_utc(window.get("resets_at"))
        observations.append({
            "idempotency_key": make_event_key("codex_rl", key, file_id, start, limit, window_type, name),
            "provider": "codex", "window_type": window_type, "limit_id": limit, "window_minutes": minutes,
            "observed_at": observed, "resets_at": iso_utc(reset) if reset and reset.year > 1970 else None,
            "used_pct": used, "remaining_pct": 100.0 - used, "source": "codex_rate_limits",
            "plan_type": plan if isinstance(plan, str) and plan in _PLANS else "",
            "rate_limit_reached_type": reached_type, "meta": meta,
        })
    return observations


def index_codex_incremental(
    codex_dir: Path | None, existing_cursors: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    base = Path(codex_dir) if codex_dir is not None else Path.home() / ".codex"
    config = read_codex_config(base)
    chatgpt = is_chatgpt_login(base)
    sessions = base / "sessions"
    cursors, events, observations, turns = {}, [], [], []
    for path in sorted(sessions.rglob("*.jsonl")):
        rel = path.relative_to(sessions).as_posix()
        key = make_event_key("codex", rel)
        old = existing_cursors.get(key)
        try:
            lines, state = read_incremental_jsonl_lines(path, old)
        except OSError:
            continue
        if state.pop("was_reset"):
            state["pending_segment_reset"] = True
            for field in ("meta_source", "cur_model", "cur_effort", "latest_rl_ts", "markers",
                          "turn_checkpoint", "active_turn"):
                state.pop(field, None)
        file_id = event_file_id(state)
        checkpoint = state.get("turn_checkpoint")
        if lines or checkpoint is None:
            try:
                turn_lines = replay_lines(path, state, lines, checkpoint)
            except OSError:
                continue
            records, checkpoint, active = _extract_codex_turns(
                turn_lines, key, file_id, checkpoint, state["byte_offset"], chatgpt,
            )
            turns.extend(records)
            state["turn_checkpoint"] = checkpoint
            if active is not None:
                state["active_turn"] = active
            else:
                state.pop("active_turn", None)
        for start, _, line in lines:
            row = json_row(line)
            if not isinstance(row.get("payload"), dict):
                continue
            event_type, payload = row.get("type"), row["payload"]
            if event_type in ("session_meta", "turn_context"):
                update_codex_context(state, event_type, payload)
            if event_type != "event_msg":
                continue
            dt = as_utc(row.get("timestamp"))
            if dt is None:
                continue
            ts = iso_utc(dt)
            subtype = payload.get("type")
            if subtype != "token_count":
                _record_codex_marker(state, subtype, ts)
                continue
            rl = payload.get("rate_limits")
            if isinstance(rl, dict):
                observations.extend(codex_rate_observations(rl, ts, key, file_id, start))
                state["latest_rl_ts"] = max(ts, state.get("latest_rl_ts", ""))
            usage = consume_codex_usage(payload.get("info"), state, chatgpt)
            if usage:
                usage.update(event_key=make_event_key("codex_u", key, file_id, start, state.get("segment_index", 0)),
                             ts=ts, session_id=key)
                events.append(usage)
        if state != old:
            cursors[key] = state
    return {"cursors": cursors, "usage_events": events, "quota_observations": observations, "turn_records": turns,
            **config, "available": base.is_dir(), "is_chatgpt_login": chatgpt}


def _set_turn_model(turn: Turn, state: dict) -> None:
    model = state.get("cur_model", "unknown")
    role = "background_guardian" if "auto-review" in model else state.get("turn_source_role", "main_chat")
    turn.data.update(model=model, base_model=model, effort=state.get("cur_effort", ""), role=role)


def _extract_codex_turns(
    lines: list, session: str, file_id: str, checkpoint: dict | None, end: int, chatgpt_login: bool,
) -> tuple[list[dict], dict, dict | None]:
    rolling = dict(checkpoint or {})
    records = []
    active = active_start = turn_ref = None
    boundaries: set[str] = set()
    worked = False
    for start, _, line in lines:
        row = json_row(line)
        event_type = row.get("type")
        payload = row.get("payload")
        if not isinstance(payload, dict):
            continue
        kind = payload.get("type") if event_type in ("event_msg", "response_item") else event_type
        if not isinstance(kind, str):
            continue
        if kind == "session_meta":
            update_codex_context(rolling, kind, payload)
            remember_context(rolling, payload)
            source = payload.get("source")
            role = classify_source_role(source, "")
            if role == "helper_agent" and "subagent" in json.dumps(source, ensure_ascii=True).lower():
                role = "subagent"
            rolling["turn_source_role"] = role
        at = as_utc(row.get("timestamp"))
        if at is None:
            continue
        ref = call_hash(payload.get("turn_id"))
        if kind in _BOUNDARIES:
            same = bool(ref and turn_ref and ref == turn_ref)
            companion = not worked and kind not in boundaries and not (ref and turn_ref and ref != turn_ref)
            if active is None or not (same or companion):
                if active is not None:
                    records.append(active.snapshot())
                active_start = dict(rolling, offset=start)
                active = Turn("codex", session, make_event_key("codex_turn", session, file_id, start), at)
                turn_ref, boundaries, worked = None, set(), False
                active.data["context_tokens"] = rolling.get("context_tokens", 0)
            if ref and turn_ref is None:
                turn_ref = ref
                active.data["turn_key"] = make_event_key("codex_turn", session, ref)
            boundaries.add(kind)
            if kind == "turn_context" or "model" in payload or "effort" in payload:
                update_codex_context(rolling, kind, payload)
            _set_turn_model(active, rolling)
            remember_context(rolling, payload)
            if not worked and (size := context_size(payload)) is not None:
                active.data["context_tokens"] = size
            if kind == "user_message":
                active.model_at = None
                active.paused = False
        elif ref and turn_ref and ref != turn_ref:
            continue

        usage = None
        if kind == "token_count":
            info = payload.get("info")
            usage = consume_codex_usage(info, rolling, chatgpt_login)
            if isinstance(info, dict):
                last = info.get("last_token_usage")
                if isinstance(last, dict):
                    remember_context(rolling, last)
                remember_context(rolling, info)
        if active is None:
            continue

        generation = kind in _GENERATION_ITEMS or (kind == "message" and payload.get("role") == "assistant")
        active.activity(at, generation=generation)
        active.timings(payload)
        if generation:
            worked = True
            active.paused = False
        if kind in _TOOL_CALLS:
            call_id = call_hash(payload.get("call_id"))
            args = payload.get("arguments", payload.get("input", payload.get("args")))
            active.call(call_id or make_event_key("unpaired_call", start), payload.get("name"), args, at)
        elif kind in _TOOL_RESULTS:
            if call_id := call_hash(payload.get("call_id")):
                active.result(call_id, payload, at)
            active.paused = False
        elif usage:
            active.data["reasoning_tokens"] += usage["reasoning_tokens"]
            active.data["billable_output_tokens"] += usage["output_tokens"]
        elif kind in ("compacted", "context_compacted"):
            size = remember_context(rolling, payload)
            active.data["premature_compacted"] |= compacted_early(size, rolling.get("context_window", 0))
            rolling.pop("context_tokens", None)
            active.model_at = None
        elif kind in ("approval_requested", "approval_pending", "exec_approval_request", "apply_patch_approval_request",
                      "command_approval_requested", "user_input_requested", "waiting_on_user", "user_pause"):
            active.paused = True
        elif kind in ("user_resume", "approval_response", "exec_approval_response", "user_input_response"):
            active.paused = False
            active.model_at = None

        if kind in ("turn_aborted", "error", "stream_error", "rate_limit", "usage_limit", "http_429"):
            if excluded := outcome_exclusion(dict(payload, status=payload.get("status") or kind)):
                active.data[EXCLUDED_FLAGS[excluded]] = True
        if kind in ("task_complete", "turn_aborted"):
            if kind == "turn_aborted":
                reason = payload.get("reason")
                user = isinstance(reason, str) and any(word in reason.lower() for word in ("user", "interrupt", "cancel"))
                active.data.update(user_aborted=user, abnormal_aborted=not user)
            records.append(active.snapshot())
            active = None

    if active is not None:
        return records, active_start, active.snapshot()
    return records, dict(rolling, offset=end), None


def _record_codex_marker(state: dict[str, Any], subtype: Any, ts: str) -> None:
    if not isinstance(subtype, str):
        return
    if "reroute" in subtype or "fallback" in subtype:
        kind = "reroute"
    elif "usage_limit" in subtype or "rate_limit" in subtype or "429" in subtype:
        kind = "quota_or_429"
    else:
        return
    state["markers"] = [*state.get("markers", [])[-127:], {"ts": ts, "kind": kind}]
