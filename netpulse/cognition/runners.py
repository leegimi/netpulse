"""Manual Codex and Antigravity CLI runs with local grading and accounting."""

import asyncio
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic
from typing import Any

from ..quota.pricing import compute_agy_turn_usd, compute_codex_cost, get_model_api_rates
from ..telemetry import effort_id, iso_utc, model_id, number, token_count
from ..telemetry.tail import make_event_key
from .canary import (
    DEFAULT_BUDGET_USD, DEFAULT_PREFLIGHT_BUDGET_USD, DEFAULT_TIMEOUT_SEC,
    MAX_PROMPT_TOKENS, MAX_RESPONSE_PARSE_TOKENS, PROVIDERS, RUN_KINDS,
    estimate_tokens, grade_canary_response, group_model,
)

_NPM_ENTRY = re.compile(r'"%dp0%[\\/](node_modules[\\/][^"\r\n]+?\.[cm]?js)"\s+%\*', re.I)


def _usable(path: Path) -> bool:
    try:
        return path.is_file() and (os.name == "nt" or path.suffix.lower() == ".py" or os.access(path, os.X_OK))
    except OSError:
        return False


def _resolve_binary(override: str | Path) -> Path | None:
    value = os.path.expandvars(os.fspath(override).strip().strip('"'))
    if not value:
        return None
    try:
        path = Path(value).expanduser()
        if _usable(path):
            return path.resolve()
        located = shutil.which(value)
        return Path(located).resolve() if located else None
    except (OSError, RuntimeError, ValueError):
        return None


def _appdata() -> Path:
    return Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))


def _local_appdata() -> Path:
    return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))


def _window_store_codex() -> list[Path]:
    program_files = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
    candidates = []
    try:
        for path in (program_files / "WindowsApps").glob("OpenAI.Codex_*/app/resources/codex.exe"):
            try:
                candidates.append((path.stat().st_mtime_ns, path))
            except OSError:
                continue
    except OSError:
        return []
    return [path for _, path in sorted(candidates, reverse=True)]


def find_codex_binary(override: str | Path | None = None) -> Path | None:
    explicit = override if override is not None else os.environ.get("NETPULSE_CODEX_BIN")
    if explicit is not None:
        return _resolve_binary(explicit)
    codex = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
    candidates = [codex / ".sandbox-bin" / "codex.exe", codex / "plugins" / ".plugin-appserver" / "codex.exe"]
    if os.name == "nt":
        candidates.extend(_window_store_codex())
        candidates.append(_appdata() / "npm" / "codex.cmd")
    if native := shutil.which("codex"):
        path = Path(native)
        if path.suffix.lower() == ".cmd":
            candidates.append(path)
        else:
            candidates.insert(0, path)
    return next((binary for path in candidates if (binary := _resolve_binary(path)) is not None), None)


def find_agy_binary(override: str | Path | None = None) -> Path | None:
    explicit = override if override is not None else os.environ.get("NETPULSE_AGY_BIN")
    if explicit is not None:
        return _resolve_binary(explicit)
    if (native := shutil.which("agy")) and (binary := _resolve_binary(native)) is not None:
        return binary
    home = Path.home()
    roots = [home / ".gemini" / "antigravity", home / ".antigravity", home / ".local"]
    names = ("agy",)
    if os.name == "nt":
        roots += [_local_appdata() / "agy", _local_appdata() / "Programs" / "Antigravity",
                  _local_appdata() / "Antigravity",
                  Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Antigravity"]
        names = ("agy.exe", "agy.cmd", "agy")
    directories = [directory for root in roots for directory in (root / "bin", root / "resources" / "app" / "bin")]
    if os.name == "nt":
        directories.append(_appdata() / "npm")
    return next((binary for directory in directories for name in names
                 if (binary := _resolve_binary(directory / name)) is not None), None)


def canary_cli_availability(overrides: dict | None = None) -> dict[str, bool]:
    overrides = overrides or {}
    return {
        "codex": find_codex_binary(overrides.get("codex")) is not None,
        "antigravity": find_agy_binary(overrides.get("antigravity")) is not None,
    }


def _command_prefix(binary: Path) -> list[str]:
    if binary.suffix.lower() == ".py":
        return [sys.executable, str(binary)]
    if os.name == "nt" and binary.suffix.lower() == ".cmd":
        # Invoke standard npm shims with Node directly, preserving argument boundaries.
        try:
            entry = _NPM_ENTRY.search(binary.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            entry = None
        if entry:
            modules = (binary.parent / "node_modules").resolve()
            script = (binary.parent / entry[1]).resolve()
            local_node = binary.with_name("node.exe")
            node = str(local_node) if _usable(local_node) else shutil.which("node")
            if node and script.is_relative_to(modules) and script.is_file():
                return [node, str(script)]
    return [str(binary)]


def estimate_canary_cost_usd(
    provider: str, model: str, prompt_tokens: int, expected_output_tokens: int = 2400,
) -> float:
    if provider == "codex":
        prices = compute_codex_cost(model, prompt_tokens, 0, expected_output_tokens)
        return prices["api_usd"] if prices["pricing_known"] else math.inf
    if provider == "antigravity":
        if get_model_api_rates(model)[3] == "Gemini Frontier (默认估算)":
            return math.inf
        return math.fsum(compute_agy_turn_usd(model, prompt_tokens, 0, expected_output_tokens)[:3])
    raise ValueError("Invalid canary provider")


def _rows(stdout_text: str):
    for line in stdout_text.splitlines():
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(row, dict):
            yield row


def _response_text(record: dict, fields: tuple[str, ...]) -> str | None:
    return next((record[field] for field in fields if isinstance(record.get(field), str)), None)


def _usage_projection(usage: dict, provider: str) -> dict[str, int]:
    codex = provider == "codex"
    cached = token_count(usage.get(
        "cached_input_tokens", usage.get("cache_read_input_tokens", usage.get("cache_read_tokens")),
    ))
    input_count = token_count(usage.get("input_tokens"))
    if "uncached_input_tokens" in usage:
        uncached = token_count(usage["uncached_input_tokens"])
    elif codex or usage.get("input_includes_cached") is True:
        cached = min(cached, input_count)
        uncached = input_count - cached
    else:
        uncached = input_count
    reasoning_names = ("reasoning_output_tokens", "reasoning_tokens") if codex else ("thinking_tokens", "reasoning_tokens")
    reasoning = next((token_count(usage[name]) for name in reasoning_names if name in usage), 0)
    output = token_count(usage.get("output_tokens"))
    if usage.get("output_includes_reasoning", usage.get("last_usage_includes_reasoning")) is False:
        output += reasoning
    return {"uncached_input": uncached, "cached_input": cached, "output_tokens": output, "reasoning_tokens": reasoning}


def parse_codex_exec_jsonl(stdout_text: str) -> dict[str, Any]:
    response, usage = None, {}
    for row in _rows(stdout_text):
        kind = row.get("type")
        item = row.get("item") if kind == "item.completed" else row
        if isinstance(item, dict) and item.get("type") == "agent_message":
            if (text := _response_text(item, ("text", "content"))) is not None:
                response = text
        if kind == "turn.completed":
            turn = row.get("turn")
            candidate = row.get("usage") or (turn.get("usage") if isinstance(turn, dict) else None)
            if isinstance(candidate, dict):
                usage = _usage_projection(candidate, "codex")
    return {"response_text": response, "usage": usage}


def parse_agy_stream_json(stdout_text: str) -> dict[str, Any]:
    response, usage, failed = None, {}, False
    for row in _rows(stdout_text):
        result = row.get("result")
        is_cli_event = row.get("event") == "result"
        if is_cli_event or row.get("type") == "result":
            item = result if isinstance(result, dict) else row
            status = item.get("status")
            if isinstance(status, str) and status.upper() != "SUCCESS":
                failed = True
                response = None
            elif (text := _response_text(item, ("response", "result", "text", "content"))) is not None:
                failed = False
                response = text[:-1] if is_cli_event and text.endswith("\n") else text
        candidate = row.get("usage") or (result.get("usage") if isinstance(result, dict) else None)
        if isinstance(candidate, dict):
            usage = _usage_projection(candidate, "antigravity")
    return {"response_text": response, "usage": usage, "failed": failed}


def new_canary_run(
    provider: str, model: str, effort: str, bundle: dict, batch_id: str, run_kind: str,
    *, run_id: str | None = None,
) -> dict:
    # The Antigravity model name sent to the CLI includes the requested effort.
    clean_effort = effort_id(effort).removeprefix("tiered-")
    base = group_model(provider, model)
    actual = model_id(model)
    if provider == "antigravity" and base:
        if clean_effort:
            actual = f"{base}-{clean_effort}"
        elif actual.startswith(base + "-"):
            clean_effort = effort_id(actual[len(base) + 1:]).removeprefix("tiered-")
    return {
        "run_id": run_id or make_event_key("canary_run", batch_id, provider),
        "batch_id": batch_id, "ts": iso_utc(datetime.now(timezone.utc)),
        "provider": provider, "run_kind": run_kind, "suite_version": bundle["suite_version"],
        "run_seq": bundle["run_seq"], "instance_id": bundle["instance_id"],
        "model": model_id(actual), "base_model": model_id(base), "effort": clean_effort,
        "status": "internal_error", "error_code": "internal_error", "excluded": True, "budget_exceeded": False,
        "total_score": 0.0, "tasks": [], "uncached_input": 0, "cached_input": 0, "output_tokens": 0,
        "reasoning_tokens": 0, "api_usd": 0.0, "codex_credits": 0.0, "latency_ms": None,
    }


def canary_usage_event(row: dict) -> dict | None:
    counts = ("uncached_input", "cached_input", "output_tokens", "reasoning_tokens")
    if not any(row[key] for key in counts):
        return None
    return {
        "event_key": make_event_key("canary_usage", row["run_id"]),
        "session_id": make_event_key("canary_session", row["run_id"]),
        "role": "canary", "is_billable": True,
        **{key: row[key] for key in ("provider", "ts", "model", "base_model", "effort", *counts, "api_usd", "codex_credits")},
    }


def _set_status(record: dict, status: str, error: str | None = None) -> None:
    record.update(status=status, excluded=status != "completed", budget_exceeded=status == "budget_exceeded",
                  error_code=error if error is not None else status if status != "completed" else "")


async def _terminate_process(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is None:
        if os.name == "nt":
            # Native npm wrappers can leave a child CLI holding the output pipes.
            taskkill = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe"
            try:
                killer = await asyncio.create_subprocess_exec(
                    str(taskkill), "/T", "/F", "/PID", str(proc.pid), stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW,
                )
            except OSError:
                killer = None
            if killer is not None:
                try:
                    await asyncio.wait_for(killer.wait(), timeout=1)
                except asyncio.TimeoutError:
                    try:
                        killer.kill()
                    except ProcessLookupError:
                        await killer.wait()
                    await killer.wait()
        else:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                await proc.wait()
        try:
            if proc.returncode is None:
                proc.kill()
        except ProcessLookupError:
            await proc.wait()


async def _collect_process(proc: asyncio.subprocess.Process, communicate: asyncio.Task) -> tuple[bytes, bytes]:
    await _terminate_process(proc)
    try:
        return await asyncio.wait_for(communicate, timeout=2)
    finally:
        await proc.wait()


async def execute_canary_run(
    provider: str, *, model: str, effort: str, bundle: dict, batch_id: str, run_kind: str = "canary",
    budget_usd: float = DEFAULT_BUDGET_USD, timeout_sec: float = DEFAULT_TIMEOUT_SEC,
    binary_override: str | Path | None = None, run_id: str | None = None,
) -> tuple[dict[str, Any], dict | None]:
    if provider not in PROVIDERS or run_kind not in RUN_KINDS:
        raise ValueError("Invalid canary options")
    record = new_canary_run(provider, model, effort, bundle, batch_id, run_kind, run_id=run_id)
    prompt = bundle["prompt_text"]
    prompt_tokens = max(estimate_tokens(prompt), token_count(bundle.get("estimated_prompt_tokens")))
    estimate = estimate_canary_cost_usd(provider, record["model"], prompt_tokens)
    cap = min(DEFAULT_BUDGET_USD, max(0.0, number(budget_usd) or 0.0))
    preflight_cap = min(DEFAULT_PREFLIGHT_BUDGET_USD, cap)
    if prompt_tokens > MAX_PROMPT_TOKENS or estimate > preflight_cap:
        _set_status(record, "budget_blocked", "model_unpriced" if math.isinf(estimate) else "budget_blocked")
        return record, None

    finder = find_codex_binary if provider == "codex" else find_agy_binary
    binary = await asyncio.to_thread(finder, binary_override)
    if binary is None:
        _set_status(record, "cli_unavailable")
        return record, None
    prefix = await asyncio.to_thread(_command_prefix, binary)
    timed_out = cancelled = False
    with tempfile.TemporaryDirectory(prefix="netpulse-canary-") as folder:
        if provider == "codex":
            command = [*prefix, "exec", "--json", "--ephemeral", "--ignore-user-config", "--sandbox", "read-only",
                       "--skip-git-repo-check", "-m", record["model"], "-c",
                       f'model_reasoning_effort="{record["effort"]}"', "-C", folder, "-"]
            stdin = prompt.encode("utf-8")
        else:
            command = [*prefix, "-p", prompt, "--model", record["model"], "--agent", "netpulse-canary",
                       "--disable-slash-commands", "--output-format", "stream-json",
                       "--print-timeout", f"{max(1, int(timeout_sec) + 5)}s"]
            stdin = None
        started = monotonic()
        try:
            proc = await asyncio.create_subprocess_exec(
                *command, cwd=folder, stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                start_new_session=os.name != "nt",
            )
        except (OSError, ValueError):
            _set_status(record, "cli_unavailable")
            return record, None
        communication = asyncio.create_task(proc.communicate(stdin))
        try:
            stdout, _ = await asyncio.wait_for(asyncio.shield(communication), timeout=timeout_sec)
        except asyncio.TimeoutError:
            timed_out = True
            try:
                stdout, _ = await _collect_process(proc, communication)
            except asyncio.TimeoutError:
                stdout = b""
        except asyncio.CancelledError:
            cancelled = True
            try:
                stdout, _ = await _collect_process(proc, communication)
            except asyncio.TimeoutError:
                stdout = b""
        record["latency_ms"] = (monotonic() - started) * 1000

    parser = parse_codex_exec_jsonl if provider == "codex" else parse_agy_stream_json
    parsed = parser(stdout.decode("utf-8", errors="replace"))
    record.update(parsed["usage"])
    if provider == "codex":
        costs = compute_codex_cost(record["model"], record["uncached_input"], record["cached_input"], record["output_tokens"])
        record.update(api_usd=costs["api_usd"], codex_credits=costs["codex_credits"])
    else:
        charges = compute_agy_turn_usd(record["model"], record["uncached_input"], record["cached_input"],
                                       record["output_tokens"])
        record["api_usd"] = math.fsum(charges[:3])
    event = canary_usage_event(record)
    # Tokens are already spent by now, so an over-cap run is still graded and kept; it is only flagged.
    over_budget = record["api_usd"] > cap
    if cancelled:
        _set_status(record, "cancelled")
    elif timed_out:
        _set_status(record, "timeout")
    elif proc.returncode != 0 or parsed.get("failed"):
        _set_status(record, "cli_failed")
    elif event is None:
        _set_status(record, "usage_unavailable")
    elif parsed["response_text"] is None:
        _set_status(record, "invalid_response")
    else:
        try:
            grades = await asyncio.to_thread(grade_canary_response, bundle, parsed["response_text"])
        except asyncio.CancelledError:
            _set_status(record, "cancelled")
            return record, event
        if grades["parse_ok"]:
            record.update(tasks=grades["tasks"], total_score=grades["total_score"])
            _set_status(record, "completed")
        else:
            error = ("response_too_long"
                     if estimate_tokens(parsed["response_text"].strip()) > MAX_RESPONSE_PARSE_TOKENS else None)
            _set_status(record, "invalid_response", error)
    record["budget_exceeded"] = over_budget
    return record, event
