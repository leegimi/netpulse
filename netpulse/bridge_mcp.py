"""Newline-delimited JSON-RPC 2.0 bridge for the local NetPulse database."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import __version__
from .cognition.canary import CANARY_EFFORTS, DEFAULT_BUDGET_USD, PROVIDERS, RUN_KINDS

if TYPE_CHECKING:
    from .db import Database
    from .scheduler import MonitorScheduler

_PROTOCOLS = ("2025-03-26", "2024-11-05")
_TOOLS = (
    {
        "name": "get_dual_summary",
        "description": "Read the local sanitized NetPulse dual-monitor summary (quota, passive cognition, and canary exam scores).",
        "inputSchema": {
            "type": "object", "properties": {"force_sync": {"type": "boolean", "default": False}},
            "additionalProperties": False,
        },
    },
    {
        "name": "run_canary",
        "description": f"Run a fixed-config, ban-safe 5-task blind intelligence exam (<= ${DEFAULT_BUDGET_USD:.2f} USD fuse, cooldown-protected).",
        "inputSchema": {
            "type": "object", "properties": {
                "provider": {"type": "string", "enum": [*PROVIDERS, "both"]},
                "run_kind": {"type": "string", "enum": list(RUN_KINDS), "default": "canary"},
                "effort": {"type": "string", "enum": list(CANARY_EFFORTS)},
            },
            "required": ["provider"], "additionalProperties": False,
        },
    },
)


@dataclass
class BridgeMcpContext:
    db: Database
    codex_dir: Path | None = None
    agy_dir: Path | None = None
    bridge_json_path: Path | None = None
    scheduler: MonitorScheduler = field(init=False)

    def __post_init__(self) -> None:
        from .scheduler import MonitorScheduler

        self.scheduler = MonitorScheduler(self.db)
        self.scheduler.codex_dir = self.codex_dir
        self.scheduler.agy_dir = self.agy_dir
        if self.bridge_json_path is not None:
            self.scheduler.bridge_json_path = self.bridge_json_path


def _error(request_id: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _tool_result(payload: dict, *, failed: bool = False) -> dict:
    return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, allow_nan=False)}],
            "structuredContent": payload, "isError": failed}


def _validate_arguments(name: str, arguments: dict) -> bool:
    if name == "get_dual_summary":
        return arguments.keys() <= {"force_sync"} and type(arguments.get("force_sync", False)) is bool
    return (arguments.keys() <= {"provider", "run_kind", "effort"}
            and arguments.get("provider") in (*PROVIDERS, "both")
            and arguments.get("run_kind", "canary") in RUN_KINDS
            and ("effort" not in arguments or arguments["effort"] in CANARY_EFFORTS))


async def _call_tool(name: str, arguments: dict, ctx: BridgeMcpContext) -> dict:
    from .db import CanaryBusyError, CanaryCooldownError

    if name == "get_dual_summary":
        summary = await ctx.scheduler.execute_dual_monitor(trigger="mcp", force=arguments.get("force_sync", False))
        return _tool_result(summary)
    try:
        run = await ctx.scheduler.execute_canary_batch(
            arguments["provider"], effort=arguments.get("effort"),
            run_kind=arguments.get("run_kind", "canary"), wait=True,
        )
    except CanaryBusyError:
        return _tool_result({"status": "busy"}, failed=True)
    except CanaryCooldownError as exc:
        return _tool_result({"status": "cooldown", "retry_after_sec": exc.retry_after_sec}, failed=True)
    return _tool_result(run, failed=not any(row["status"] == "completed" for row in run["runs"]))


async def handle_jsonrpc_message(msg: dict, ctx: BridgeMcpContext) -> dict | None:
    if not isinstance(msg, dict):
        return _error(None, -32600, "Invalid Request")
    request_id = msg.get("id")
    if request_id is not None and type(request_id) not in (str, int):
        return _error(None, -32600, "Invalid Request")
    method = msg.get("method")
    if msg.get("jsonrpc") != "2.0" or not isinstance(method, str):
        return _error(request_id, -32600, "Invalid Request")
    if method == "notifications/initialized" or "id" not in msg:
        return None
    params = msg.get("params", {})
    if not isinstance(params, dict):
        return _error(request_id, -32602, "Invalid params")
    if method == "initialize":
        version = params.get("protocolVersion")
        result = {
            "protocolVersion": version if version in _PROTOCOLS else _PROTOCOLS[0],
            "capabilities": {"tools": {}}, "serverInfo": {"name": "netpulse-bridge", "version": __version__},
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": list(_TOOLS)}
    elif method == "tools/call":
        name, args = params.get("name"), params.get("arguments", {})
        if name not in ("get_dual_summary", "run_canary"):
            return _error(request_id, -32602, "Unknown tool")
        if params.keys() - {"name", "arguments", "_meta"} or not isinstance(args, dict) or not _validate_arguments(name, args):
            return _error(request_id, -32602, "Invalid tool arguments")
        try:
            result = await _call_tool(name, args, ctx)
        except Exception as exc:
            print(f"NetPulse tool failed ({type(exc).__name__})", file=sys.stderr)
            return _error(request_id, -32603, "Internal error")
    else:
        return _error(request_id, -32601, "Method not found")
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


async def _serve(args: argparse.Namespace) -> None:
    from .db import DEFAULT_DB_PATH, Database

    db = Database(args.db if args.db is not None else DEFAULT_DB_PATH)
    await db.init()
    ctx = BridgeMcpContext(db, args.codex_dir, args.agy_dir, args.bridge_json)
    try:
        while line := await asyncio.to_thread(sys.stdin.buffer.readline):
            if not line.strip():
                continue
            try:
                message = json.loads(line)
            except (ValueError, RecursionError):
                reply = _error(None, -32700, "Parse error")
            else:
                reply = await handle_jsonrpc_message(message, ctx)
            if reply is not None:
                print(json.dumps(reply, ensure_ascii=True, allow_nan=False), flush=True)
    finally:
        await ctx.scheduler.stop()
        await db.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="NetPulse local MCP stdio bridge")
    parser.add_argument("--db", type=Path)
    parser.add_argument("--codex-dir", type=Path)
    parser.add_argument("--agy-dir", type=Path)
    parser.add_argument("--bridge-json", type=Path)
    try:
        asyncio.run(_serve(parser.parse_args(argv)))
    except Exception as exc:
        print(f"NetPulse bridge failed ({type(exc).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
