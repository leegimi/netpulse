"""Incremental Antigravity transcript usage and sanitized error counters."""

import json
import re
from pathlib import Path
from typing import Any

from ..cognition import (
    EXCLUDED_FLAGS, Turn, call_hash, compacted_early, context_size, json_row,
    outcome_exclusion, remember_context, replay_lines,
)
from ..quota.pricing import compute_agy_turn_usd
from . import EFFORTS, as_utc, iso_utc, model_id, token_count
from .tail import event_file_id, make_event_key, read_incremental_jsonl_lines

EFFORT_SUFFIXES = sorted(EFFORTS - {"default", "none"}, key=len, reverse=True)
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)
_ERROR_STATUSES = frozenset({"ERROR", "FAILED", "ABORTED", "CANCELLED", "CANCELED", "TIMEOUT"})


def split_agy_model_effort(model_id: str) -> tuple[str, str]:
    raw = (model_id or "unknown").strip()
    low = raw.lower()
    for effort in EFFORT_SUFFIXES:
        suffix = f"-{effort}"
        if low.endswith(suffix):
            return raw[:-len(suffix)], effort
    return raw, "default"


def classify_agy_error(obj: dict[str, Any]) -> tuple[str, str]:
    error = obj.get("error") or obj.get("content") or obj.get("status")
    if isinstance(error, dict):
        text = json.dumps(error, ensure_ascii=False).lower()
    elif isinstance(error, str):
        text = error.lower()
    else:
        text = ""
    quota_error = any(word in text for word in ("429", "quota", "rate limit", "exhausted", "capacity"))
    raw_status = obj.get("status")
    status = raw_status.upper() if isinstance(raw_status, str) else "ERROR"
    return "quota_or_429" if quota_error else "model_error", status if status in _ERROR_STATUSES else "ERROR"


def index_agy_incremental(
    agy_dir: Path | None, existing_cursors: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    base = Path(agy_dir) if agy_dir is not None else Path.home() / ".gemini" / "antigravity"
    brain = base / "brain"
    paths = sorted(brain.glob("*/.system_generated/logs/transcript.jsonl"))
    conversations = {path.parents[2].name.lower(): path for path in paths}
    ids = {conv: make_event_key("agy", conv) for conv in conversations}
    subagents = set()
    for path in paths:
        for evidence in (path.parents[2] / "browser_evidence").glob("*"):
            child = evidence.name.lower()
            if child in ids and evidence.is_dir():
                subagents.add(ids[child])
    cursors, events, error_events, turns = {}, [], [], []
    for conv, path in conversations.items():
        key = ids[conv]
        old = existing_cursors.get(key)
        try:
            lines, state = read_incremental_jsonl_lines(path, old)
        except OSError:
            continue
        if state.pop("was_reset"):
            for field in ("saw_invoke_subagent", "referenced_subagents", "errors", "turn_checkpoint", "active_turn"):
                state.pop(field, None)
        refs = set(state.get("referenced_subagents", []))
        file_id = event_file_id(state)
        checkpoint = state.get("turn_checkpoint")
        if lines or checkpoint is None:
            try:
                turn_lines = replay_lines(path, state, lines, checkpoint)
            except OSError:
                continue
            records, checkpoint, active = _extract_agy_turns(turn_lines, key, file_id, checkpoint, state["byte_offset"])
            turns.extend(records)
            state["turn_checkpoint"] = checkpoint
            if active is not None:
                state["active_turn"] = active
            else:
                state.pop("active_turn", None)
        for start, _, line in lines:
            row = json_row(line)
            kind = row.get("type")
            if kind == "PLANNER_RESPONSE":
                calls = row.get("tool_calls")
                if isinstance(calls, list) and any(
                    isinstance(call, dict) and call.get("name") == "invoke_subagent" for call in calls
                ):
                    state["saw_invoke_subagent"] = True
                event = _planner_usage(row, key, file_id, start)
                if event:
                    events.append(event)
            elif kind == "GENERIC" and state.get("saw_invoke_subagent"):
                content = row.get("content")
                if isinstance(content, str) and "conversation" in content.lower():
                    refs.update(make_event_key("agy", child.lower())
                                for child in UUID_RE.findall(content) if child.lower() != conv)
            elif kind == "ERROR_MESSAGE":
                dt = as_utc(row.get("created_at"))
                if dt:
                    category, status = classify_agy_error(row)
                    error = {"kind": category, "status": status, "ts": iso_utc(dt), "conv_prefix": key[:8]}
                    state["errors"] = [*state.get("errors", [])[-127:], error]
                    error_events.append(error)
        if refs:
            state["referenced_subagents"] = sorted(refs)
        subagents.update(refs)
        if state != old:
            cursors[key] = state

    for event in (*events, *turns):
        if event["session_id"] in subagents:
            event["role"] = "subagent"
    for key in subagents.intersection(cursors):
        if active := cursors[key].get("active_turn"):
            active["role"] = "subagent"
    return {"available": brain.is_dir(), "cursors": cursors, "usage_events": events,
            "error_events": error_events, "subagent_sessions": sorted(subagents), "turn_records": turns}


def _agy_terminal_planner(row: dict, status: str) -> bool:
    # Empty DONE steps also occur mid-turn. A final response has text or a stop marker.
    return (status in _ERROR_STATUSES or status in ("COMPLETED", "FINISHED", "SUCCESS", "SUCCEEDED")
            or row.get("is_final") is True or row.get("end_turn") is True
            or row.get("finish_reason") in ("stop", "end_turn", "STOP", "END_TURN")
            or (status not in ("RUNNING", "PENDING", "IN_PROGRESS")
                and isinstance(row.get("content"), str) and bool(row["content"].strip())))


def _set_agy_turn_model(turn: Turn, rolling: dict) -> None:
    model = rolling.get("cur_model", "unknown")
    base, effort = split_agy_model_effort(model)
    turn.data.update(model=model, base_model=base, effort=effort)


def _extract_agy_turns(
    lines: list, session: str, file_id: str, checkpoint: dict | None, end: int,
) -> tuple[list[dict], dict, dict | None]:
    rolling = dict(checkpoint or {})
    records = []
    active = active_start = single_call = adjacent_step = None
    anonymous: set[str] = set()
    terminal_planner = False
    for start, _, line in lines:
        row = json_row(line)
        at = as_utc(row.get("created_at"))
        if at is None:
            continue
        kind = row.get("type")
        step = row.get("step_index")
        step = step if type(step) is int else None
        status = row["status"].upper() if isinstance(row.get("status"), str) else ""
        if kind == "USER_INPUT":
            if active is not None:
                records.append(active.snapshot())
            active_start = dict(rolling, offset=start)
            active = Turn("antigravity", session, make_event_key("agy_turn", session, file_id, start), at)
            active.data["context_tokens"] = remember_context(rolling, row) or 0
            first_context_known = context_size(row) is not None
            if model := model_id(row.get("model"), ""):
                rolling["cur_model"] = model
            _set_agy_turn_model(active, rolling)
            single_call = adjacent_step = None
            anonymous.clear()
            terminal_planner = False
        elif kind == "PLANNER_RESPONSE":
            if model := model_id(row.get("model"), ""):
                rolling["cur_model"] = model
            context = context_size(row)
            if context is not None:
                if context == row.get("input_tokens"):
                    context += token_count(row.get("cache_read_tokens"))
                rolling["context_tokens"] = context
            remember_context(rolling, {name: row.get(name) for name in ("context_window", "model_context_window")})
            if active is None:
                continue
            _set_agy_turn_model(active, rolling)
            if active.data["ttft_ms"] is None:
                active.data["ttft_ms"] = max(0.0, (at - active.started).total_seconds() * 1000)
                if not first_context_known and context is not None:
                    active.data["context_tokens"] = context
            active.activity(at, generation=True)
            for call_id in anonymous:
                active.pending.pop(call_id, None)
            anonymous.clear()
            calls = row.get("tool_calls")
            calls = [call for call in calls if isinstance(call, dict)] if isinstance(calls, list) else []
            single_call = adjacent_step = None
            for index, call in enumerate(calls):
                call_id = call_hash(call.get("call_id")) or call_hash(call.get("id"))
                if call_id is None:
                    call_id = make_event_key("agy_call", start, index)
                    anonymous.add(call_id)
                active.call(call_id, call.get("name"), call.get("args", call.get("arguments")), at)
                if len(calls) == 1:
                    single_call, adjacent_step = call_id, step
            thinking, visible = row.get("thinking"), row.get("content")
            truncated = row.get("truncated_fields")
            complete = not isinstance(truncated, (list, dict, str)) or (
                "thinking" not in truncated and "content" not in truncated
            )
            if complete and isinstance(thinking, str) and isinstance(visible, str):
                active.data["thinking_observable"] = True
                active.data["thinking_chars"] += len(thinking)
                active.data["visible_chars"] += len(visible)
            terminal_planner = not calls and _agy_terminal_planner(row, status)
            if terminal_planner and (not active.pending or status in _ERROR_STATUSES):
                if status in _ERROR_STATUSES:
                    _mark_agy_abort(active, row, status)
                records.append(active.snapshot())
                active = None
        elif active is not None:
            active.activity(at)
            if kind == "GENERIC":
                call_id = call_hash(row.get("call_id")) or call_hash(row.get("tool_call_id"))
                if call_id is None and single_call and (step is None or adjacent_step is None
                                                        or step in (adjacent_step, adjacent_step + 1)):
                    call_id, adjacent_step = single_call, step
                if call_id and active.result(call_id, row, at):
                    if call_id == single_call:
                        single_call = adjacent_step = None
                    if terminal_planner and not active.pending:
                        records.append(active.snapshot())
                        active = None
            else:
                single_call = adjacent_step = None
                marker = row.get("source", row.get("kind"))
                if (kind == "COMPACTED" or row.get("compacted") is True or row.get("is_compaction") is True
                        or marker in ("compaction", "compacted", "context_compaction")):
                    size = remember_context(rolling, row)
                    active.data["premature_compacted"] |= compacted_early(size, rolling.get("context_window", 0))
                    rolling.pop("context_tokens", None)
                    active.model_at = None
                if kind == "ERROR_MESSAGE":
                    _mark_agy_abort(active, row, status)
                    records.append(active.snapshot())
                    active = None

    if active is not None:
        return records, active_start, active.snapshot()
    return records, dict(rolling, offset=end), None


def _mark_agy_abort(turn: Turn, row: dict, status: str) -> None:
    error = row.get("error") or row.get("content") or status
    excluded = outcome_exclusion({"error": error, "status": status})
    if excluded:
        turn.data[EXCLUDED_FLAGS[excluded]] = True
    elif status in ("CANCELLED", "CANCELED") or row.get("user_aborted") is True:
        turn.data["user_aborted"] = True
    else:
        turn.data["abnormal_aborted"] = True


def _planner_usage(row: dict[str, Any], key: str, file_id: str, start: int) -> dict[str, Any] | None:
    dt = as_utc(row.get("created_at"))
    if dt is None:
        return None
    model = model_id(row.get("model"))
    base, effort = split_agy_model_effort(model)
    uncached = token_count(row.get("input_tokens"))
    cached = token_count(row.get("cache_read_tokens"))
    output = token_count(row.get("output_tokens"))
    thinking = row.get("thinking")
    thinking_chars = len(thinking) if isinstance(thinking, str) else 0
    usd_in, usd_cached, usd_out, saved = compute_agy_turn_usd(model, uncached, cached, output, dt)
    return {
        "event_key": make_event_key("agy_u", key, file_id, start),
        "provider": "antigravity", "session_id": key, "role": "main_chat",
        "model": model, "base_model": base, "effort": effort, "ts": iso_utc(dt),
        "uncached_input": uncached, "cached_input": cached, "output_tokens": output,
        "thinking_chars": thinking_chars, "has_thinking": thinking_chars > 0,
        "is_cold_rebill": cached == 0 and uncached >= 50_000,
        "is_billable": True, "api_usd": usd_in + usd_cached + usd_out, "cache_saved_usd": saved,
    }
