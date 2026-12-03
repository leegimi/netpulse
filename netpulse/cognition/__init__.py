"""Shared per-turn counters for local, passive cognition telemetry."""

import json
import ntpath
import posixpath
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from ..telemetry import iso_utc, number, token_count
from ..telemetry.tail import make_event_key, read_incremental_jsonl_lines

TURN_IDS = ("turn_key", "provider", "session_id", "role", "model", "base_model", "effort", "started_at", "ended_at")
TURN_COUNTS = (
    "context_tokens", "tool_calls_total", "tool_calls_decidable", "tool_calls_failed", "tool_calls_unknown",
    "tool_retries", "edit_calls_total", "edit_repeat_3plus", "edit_rewrite_after_fail", "reasoning_tokens",
    "billable_output_tokens", "thinking_chars", "visible_chars", "success_tool_steps", "long_stall_count",
)
TURN_FLAGS = (
    "thinking_observable", "user_aborted", "abnormal_aborted", "premature_compacted",
    "excluded_perm_denied", "excluded_rate_limited", "excluded_tool_unavailable",
)
TURN_TIMINGS = ("ttft_ms", "duration_ms")
ROLES = frozenset({"main_chat", "subagent", "background_guardian", "helper_agent", "canary"})
EXCLUDED_FLAGS = {
    "permission_denied": "excluded_perm_denied",
    "rate_limited": "excluded_rate_limited",
    "tool_unavailable": "excluded_tool_unavailable",
    "user_aborted": "user_aborted",
}

_EDIT_TOOLS = frozenset({
    "apply_patch", "edit_file", "write_file", "write_to_file", "replace_file_content", "multi_replace_file_content",
})
_TARGET_FIELDS = frozenset({
    "path", "filepath", "absolutepath", "target", "targetfile", "targetfilepath",
    "filename", "file", "files", "paths", "directorypath", "notebookpath", "fileuri", "uri",
})
_COMMAND_FIELDS = frozenset({"cmd", "command", "commandline", "shellcommand"})
_WORKDIR_FIELDS = frozenset({"cwd", "workdir", "workingdirectory"})
_PATCH_HEADER = re.compile(r"^\*\*\* (?:Update File|Add File|Delete File|Move to): (.+)$", re.M)
_PATCH_CALL = re.compile(r"\btools\.apply_patch\s*\(")
_EXIT_CODE = re.compile(r"\b(?:exit(?:ed with)?|return) code\s*[:=]?\s*(-?\d{1,9})\b", re.I)
_FAILURE = re.compile(r"(?<![\w-])(?:error(?:s)?|failed|failure|traceback)(?![\w-])", re.I)
_RATE_LIMIT = re.compile(
    r"(?<![a-z0-9])(?:429|(?:rate|usage)[_ -]?limit(?:ed|ing)?|quota|resource[_ -]exhausted"
    r"|capacity[_ -](?:exhausted|unavailable))(?![a-z0-9])", re.I,
)
_PERMISSION = re.compile(
    r"permission[_ -]denied|access[_ -]denied|operation not permitted|approval (?:denied|required|rejected)"
    r"|sandbox.{0,45}(?:denied|refus|restrict|blocked|policy|prohibit)|(?:denied|blocked) by (?:the )?sandbox"
    r"|outside (?:of )?(?:the )?(?:writable roots|workspace)|read.only (?:file system|sandbox|mode)", re.I,
)
_UNAVAILABLE = re.compile(
    r"(?:unknown|unavailable|disabled|unsupported|missing|unregistered) tool"
    r"|\btool[_-](?:unavailable|disabled|not[_-](?:found|registered|enabled))\b"
    r"|tool.{0,45}(?:not (?:found|available|registered|supported|recognized|enabled)|is unavailable)"
    r"|server (?:is )?(?:unavailable|not connected)"
    r"|(?:command not found|not recognized as an internal or external command|executable not found)", re.I,
)
_SUCCESS = frozenset({"done", "success", "succeeded", "successful", "ok", "completed", "finished"})
_FAILURE_STATUS = frozenset({"error", "failed", "failure", "aborted", "cancelled", "canceled", "timeout"})
_WAITING = frozenset({"running", "in_progress", "pending", "waiting", "started"})


def replay_lines(path: Path, state: dict, lines: list, checkpoint: dict | None) -> list:
    """Backfill a P0 cursor once, then reread only the unfinished turn on changes."""
    offset = checkpoint.get("offset", 0) if checkpoint is not None else 0
    end = state["byte_offset"]
    if offset == end:
        return []
    if lines and lines[0][0] == offset:
        return lines
    replay, latest = read_incremental_jsonl_lines(path, {"byte_offset": offset})
    if latest["file_id"] != state["file_id"] or latest["byte_offset"] < end:
        raise OSError("Telemetry log changed during turn replay")
    return [line for line in replay if line[1] <= end]


def json_row(line: str) -> dict:
    try:
        row = json.loads(line)
    except (ValueError, RecursionError):
        return {}
    return row if isinstance(row, dict) else {}


def context_size(row: dict) -> int | None:
    for field in ("context_tokens", "context_token_count", "input_context_tokens", "context_size", "input_tokens"):
        value = row.get(field)
        if type(value) is int and 0 <= value < 2**53:
            return value
    return None


def compacted_early(context: int | None, window: int = 0) -> bool:
    return context is not None and (context < 80_000 or (window > 0 and context * 2 < window))


def call_hash(value: Any) -> str | None:
    if (isinstance(value, str) and value) or type(value) is int:
        return make_event_key("call", json.dumps(value, ensure_ascii=True))
    return None


def _target_hash(value: str) -> str:
    if "\\" in value or ntpath.splitdrive(value)[0]:
        value = ntpath.normcase(ntpath.normpath(value))
    else:
        value = posixpath.normpath(value)
    return make_event_key("t", value.encode("utf-8", errors="replace").decode("utf-8"))[:12]


def _tool_identity(name: str, arguments: Any) -> tuple[str, set[str], bool]:
    """Only the in-memory matcher sees paths, commands or tool arguments."""
    if isinstance(arguments, str) and arguments.lstrip().startswith(("{", "[")):
        try:
            arguments = json.loads(arguments)
        except (ValueError, RecursionError):
            arguments = arguments.strip()
    fields = {}
    if isinstance(arguments, dict):
        fields = {re.sub(r"[^a-z]", "", key.lower()): value for key, value in arguments.items()}
    targets = set()
    argument_text = arguments if isinstance(arguments, str) else fields.get("patch", fields.get("input"))
    if name == "exec":
        script = fields.get("code", argument_text)
        if (isinstance(script, str) and "*** Begin Patch" in script and _PATCH_HEADER.search(script)
                and _PATCH_CALL.search(script)):
            # Codex can send a literal patch through the exec tool wrapper.
            name, argument_text = "apply_patch", script
    if name in _EDIT_TOOLS:
        if isinstance(argument_text, str):
            targets.update(_target_hash(path) for path in _PATCH_HEADER.findall(argument_text.replace("\r\n", "\n")))
    for field in fields.keys() & _TARGET_FIELDS:
        values = fields[field] if isinstance(fields[field], list) else [fields[field]]
        targets.update(_target_hash(value) for value in values if isinstance(value, str) and value.strip())
    command = next((value for field, value in fields.items()
                    if field in _COMMAND_FIELDS and isinstance(value, (str, list))), None)
    cwd = next((value for field, value in fields.items()
                if field in _WORKDIR_FIELDS and isinstance(value, str) and value), None)
    if command is not None:
        match_key = make_event_key("command", json.dumps(command, ensure_ascii=True), _target_hash(cwd) if cwd else "")
    elif targets:
        match_key = make_event_key("targets", sorted(targets))
    else:
        match_key = make_event_key("arguments", json.dumps(arguments, ensure_ascii=True, sort_keys=True))
    return make_event_key("tool", json.dumps(name, ensure_ascii=True), match_key), targets, name in _EDIT_TOOLS


def _result_text(payload: dict) -> str:
    return "\n".join(
        value if isinstance(value, str) else json.dumps(value, ensure_ascii=True)
        for key in ("error", "message", "reason", "status", "output", "result", "content", "code")
        if (value := payload.get(key)) is not None
    )


def outcome_exclusion(payload: dict) -> str | None:
    return _text_exclusion(_result_text(payload))


def _text_exclusion(text: str) -> str | None:
    if _PERMISSION.search(text):
        return "permission_denied"
    if _RATE_LIMIT.search(text):
        return "rate_limited"
    if _UNAVAILABLE.search(text):
        return "tool_unavailable"
    return None


def _structured_outcome(payload: dict) -> str | None:
    status = payload.get("status")
    status = status.lower() if isinstance(status, str) else ""
    exit_code = payload.get("exit_code", payload.get("exitCode", payload.get("returncode")))
    if payload.get("error") or payload.get("is_error") is True or payload.get("isError") is True:
        return "failure"
    if type(exit_code) is int or (isinstance(exit_code, str) and re.fullmatch(r"-?[0-9]{1,9}", exit_code)):
        return "success" if int(exit_code) == 0 else "failure"
    if payload.get("success") is False or status in _FAILURE_STATUS:
        return "failure"
    if payload.get("success") is True:
        return "success"
    if status in _WAITING:
        return "pending"
    return None


def tool_outcome(payload: dict) -> str:
    result = _structured_outcome(payload)
    for field in ("output", "result"):
        if result is None and isinstance(payload.get(field), dict):
            result = _structured_outcome(payload[field])
    if result in ("success", "pending"):
        return result
    text = _result_text(payload)
    # JSONL tool outputs often nest plain-text execution metadata in a list.
    exit_match = _EXIT_CODE.search(text)
    if result is None and exit_match and int(exit_match.group(1)) == 0:
        return "success"
    if excluded := _text_exclusion(text):
        return excluded
    if result == "failure" or exit_match or _FAILURE.search(text):
        return "failure"
    status = payload.get("status")
    if isinstance(status, str) and status.lower() in _SUCCESS:
        return "success"
    if any(isinstance(payload.get(field), (str, list, dict, bool)) for field in ("output", "result", "content")):
        return "success"
    return "unknown"


class Turn:
    """An unfinished turn and its ephemeral tool matching state."""

    def __init__(self, provider: str, session: str, key: str, at: datetime) -> None:
        self.started = self.last_at = at
        self.model_at: datetime | None = None
        self.paused = False
        self.pending: dict[str, tuple[int, str]] = {}
        self.seen_calls: set[str] = set()
        self.failed: dict[str, tuple[int, datetime]] = {}
        self.edits: dict[str, int] = {}
        self.last_failed: int | None = None
        self.data = {
            **dict.fromkeys(TURN_COUNTS, 0), **dict.fromkeys(TURN_FLAGS, False), **dict.fromkeys(TURN_TIMINGS),
            "provider": provider, "session_id": session, "turn_key": key, "role": "main_chat",
            "model": "unknown", "base_model": "unknown", "effort": "", "started_at": iso_utc(at),
        }

    def activity(self, at: datetime, *, generation: bool = False) -> None:
        self.last_at = max(at, self.last_at)
        if generation:
            if self.model_at and not self.pending and not self.paused and (at - self.model_at).total_seconds() >= 15:
                self.data["long_stall_count"] += 1
            self.model_at = at

    def timings(self, payload: dict) -> None:
        for key, names in (("ttft_ms", ("time_to_first_token_ms", "ttft_ms")), ("duration_ms", ("duration_ms",))):
            for name in names:
                value = number(payload.get(name))
                if value is not None and value >= 0:
                    self.data[key] = value
                    break

    def call(self, key: str, name: Any, args: Any, at: datetime) -> None:
        if key in self.seen_calls:
            return
        self.seen_calls.add(key)
        name = name.lower().rsplit("__", 1)[-1].rsplit(".", 1)[-1] if isinstance(name, str) else ""
        identity, targets, is_edit = _tool_identity(name, args)
        self.data["tool_calls_total"] += 1
        position = self.data["tool_calls_total"]
        self.failed = {key: failed for key, failed in self.failed.items()
                       if position - failed[0] <= 3 and (at - failed[1]).total_seconds() <= 120}
        if previous := self.failed.get(identity):
            if 0 <= (at - previous[1]).total_seconds() and previous[0] < position:
                self.data["tool_retries"] += 1
                del self.failed[identity]
        if is_edit:
            self.data["edit_calls_total"] += 1
            for target in targets:
                self.edits[target] = self.edits.get(target, 0) + 1
            self.data["edit_repeat_3plus"] += any(self.edits[target] >= 3 for target in targets)
            self.data["edit_rewrite_after_fail"] += self.last_failed == position - 1
        self.pending[key] = (position, identity)

    def result(self, key: str, payload: dict, at: datetime) -> bool:
        if key not in self.pending:
            return False
        outcome = tool_outcome(payload)
        if outcome in ("pending", "unknown"):
            return False
        position, identity = self.pending.pop(key)
        if outcome == "failure":
            self.data["tool_calls_decidable"] += 1
            self.data["tool_calls_failed"] += 1
            previous = self.failed.get(identity)
            if previous is None or at >= previous[1]:
                self.failed[identity] = (self.data["tool_calls_total"], at)
            self.last_failed = max(self.last_failed or 0, position)
        elif outcome == "success":
            self.data["tool_calls_decidable"] += 1
            self.data["success_tool_steps"] += 1
        else:
            self.data[EXCLUDED_FLAGS[outcome]] = True
        self.model_at = at
        return True

    def snapshot(self) -> dict:
        record = dict(self.data, ended_at=iso_utc(self.last_at))
        record["tool_calls_unknown"] = record["tool_calls_total"] - record["tool_calls_decidable"]
        if record["duration_ms"] is None:
            record["duration_ms"] = (self.last_at - self.started).total_seconds() * 1000
        return record


def remember_context(state: dict, payload: dict) -> int | None:
    size = context_size(payload)
    if size is not None:
        state["context_tokens"] = size
    window = token_count(payload.get("model_context_window")) or token_count(payload.get("context_window"))
    if window:
        state["context_window"] = window
    return state.get("context_tokens")
