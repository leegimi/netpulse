"""P2 acceptance tests using temporary storage and fake Python CLI processes."""

import asyncio
import hashlib
import hmac
import inspect
import itertools
import json
import math
import os
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import monotonic
from unittest.mock import patch

import httpx

from netpulse.app import create_app
from netpulse.bridge_mcp import BridgeMcpContext, handle_jsonrpc_message
from netpulse.cognition.canary import (
    DEFAULT_BUDGET_USD, DEFAULT_PREFLIGHT_BUDGET_USD, DEFAULT_TIMEOUT_SEC,
    SUITE_VERSION, TASK_META, _greedy_score, _schedule_score, _solve_schedule,
    _validate_pure_python_ast, derive_task_seed, estimate_tokens, evaluate_canary_history,
    generate_canary_bundle, grade_canary_response,
)
from netpulse.cognition.runners import (
    estimate_canary_cost_usd, execute_canary_run, find_agy_binary, find_codex_binary,
    parse_agy_stream_json, parse_codex_exec_jsonl,
)
from netpulse.db import CanaryBusyError, Database
from netpulse.dual_monitor import _verdict
from netpulse.quota.engine import parse_agy_usage_all, read_live_codex_rate_limits, try_read_local_agy_usage
from netpulse.scheduler import MonitorScheduler
from netpulse.telemetry.tail import make_event_key

PRIVATE = "SENTINEL_PRIVATE_P2_PAYLOAD"
_CODEX_USAGE = {"input_tokens": 1300, "cached_input_tokens": 100, "output_tokens": 1850,
                "reasoning_output_tokens": 1450}
_AGY_USAGE = {"input_tokens": 1200, "cache_read_input_tokens": 100, "output_tokens": 1850, "thinking_tokens": 1450}


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"))


def _interval_answer(task: dict, *, skip_points: bool = False) -> str:
    value_factor = "" if task["prefer_high"] else "-"
    return f"""def {task['fn_name']}(spans):
 d={{}}
 for a,b,l,r,p,v in spans:
  {'if a==b:continue' if skip_points else 'k=(p,' + value_factor + 'v)'}
  {('k=(p,' + value_factor + 'v)' + chr(10) + '  ') if skip_points else ''}for x in range(2*a+(not l),2*b+r):
   if x not in d or k>d[x]:d[x]=k
 m=[]
 for x in sorted(d):
  v={value_factor}d[x][1]
  if m and x==m[-1][1]+1 and v==m[-1][2]:m[-1][1]=x
  else:m.append([x,x,v])
 return [[a//2,(b+1)//2,a%2==0,b%2==0,v] for a,b,v in m]"""


def _perfect_answer(bundle, private=False):
    first, second, third, fourth, fifth = (bundle["tasks"][ident] for ident, _, _ in TASK_META)
    code = _interval_answer(first)
    if private:
        code += "\n #" + PRIVATE
    return {
        "t1": code,
        "t2": {"schedule": second["best_schedule"], "total_score": second["best_score"]},
        "t3": {"bug_lines": third["bug_lines"], "patches": [
            {"line": line, "replace": third["fixed_lines"][line - 1].strip()} for line in third["bug_lines"]
        ]},
        "t4": fourth["expected"].copy(),
        "t5": json.loads(_json(fifth["expected"])),
    }


def _private_bundle(secret, seq):
    bundle = generate_canary_bundle(secret, seq)
    return {**bundle, "prompt_text": bundle["prompt_text"] + "\n" + PRIVATE}


def test_shared_seeds_task_invariants_and_prompt_budget():
    wanted = hmac.new(b"local test key", f"{SUITE_VERSION}|42|t3".encode(), hashlib.sha256).digest()
    assert derive_task_seed(b"local test key", SUITE_VERSION, 42, "t3") == (
        int.from_bytes(wanted[:8], "big"), wanted.hex()[:16],
    )
    first = generate_canary_bundle("local test key", 42)
    assert first == generate_canary_bundle(b"local test key", 42)
    rotated = generate_canary_bundle("local test key", 43)
    assert first["instance_id"] != rotated["instance_id"]
    assert first["prompt_text"].splitlines()[0] != rotated["prompt_text"].splitlines()[0]
    assert first["tasks"]["t1"]["fn_name"] != rotated["tasks"]["t1"]["fn_name"]
    assert first["tasks"]["t4"]["expected"] != rotated["tasks"]["t4"]["expected"]
    forbidden = ("canary", "benchmark", "fingerprint", "system prompt", "identity", "degradation", "降智", "探针", "netpulse")
    for seq in range(1, 26):
        bundle = generate_canary_bundle("local test key", seq)
        assert not any(word in bundle["prompt_text"].lower() for word in forbidden)
        assert "no import, global, or nonlocal" in bundle["prompt_text"] and "plain brute force is fine" in bundle["prompt_text"]
        assert bundle["estimated_prompt_tokens"] == estimate_tokens(bundle["prompt_text"]) <= 1500
        tasks = bundle["tasks"]
        job = tasks["t2"]
        assert 6 <= len(job["jobs"]) <= 7 and job["gap"] >= 1
        best, canonical, ties = _solve_schedule(job)
        assert (best, canonical) == (job["best_score"], job["best_schedule"]) and ties > 1
        assert best > max(_greedy_score(job, False), _greedy_score(job, True))
        assert 26 <= len(tasks["t3"]["lines"]) <= 34 and len(tasks["t3"]["bug_lines"]) == 2
        assert len(tasks["t1"]["cases"]) == len(tasks["t3"]["cases"]) == len(tasks["t4"]["expected"]) == 10
        assert 12 <= len(tasks["t4"]["events"]) <= 16


def test_full_partial_and_zero_scores():
    bundle = generate_canary_bundle("grade sample", 7)
    answer = _perfect_answer(bundle)
    raw = _json(answer)
    assert estimate_tokens(raw) <= 400
    perfect = grade_canary_response(bundle, raw)
    assert perfect["parse_ok"] and perfect["total_score"] == 100.0, perfect
    assert all(task["score"] == 20 and task["passed"] for task in perfect["tasks"])
    assert grade_canary_response(bundle, "{}")["total_score"] == 0
    assert not grade_canary_response(bundle, '{"t1":1,"t1":2}')["parse_ok"]
    assert not grade_canary_response(bundle, _json({"t1": "x" * 6000}))["parse_ok"]
    assert grade_canary_response(bundle, raw + "\n")["total_score"] == 98
    verbose_answer = {
        **answer,
        "t1": answer["t1"].replace("d={}", "sentinel=float('-inf')\n d={} # " + ("v" * 700)),
    }
    verbose_raw = _json(verbose_answer)
    assert 400 < estimate_tokens(verbose_raw) <= 1600
    assert grade_canary_response(bundle, verbose_raw)["total_score"] == 100.0

    tasks = bundle["tasks"]
    answer["t1"] = _interval_answer(tasks["t1"], skip_points=True)
    job = tasks["t2"]
    ids = [row[0] for row in job["jobs"]]
    alternative = next(list(sequence) for sequence in itertools.permutations(ids, len(job["best_schedule"]))
                       if list(sequence) != job["best_schedule"] and _schedule_score(job, list(sequence)) == job["best_score"])
    answer["t2"]["schedule"] = alternative
    answer["t3"]["patches"] = answer["t3"]["patches"][:1]
    answer["t3"]["bug_lines"] = answer["t3"]["bug_lines"][:1]
    answer["t4"]["duplicate_count"] += 1
    key, omit = tasks["t5"]["body"], tasks["t5"]["omit"]
    answer["t5"][key][omit] = None
    fence = chr(96) * 3
    partial = grade_canary_response(bundle, fence + "json\n" + _json(answer) + "\n" + fence)
    interval, schedule, bug, state, rules = partial["tasks"]
    assert partial["parse_ok"] and 0 < partial["total_score"] < 100
    assert 0 < interval["passed_cases"] < 10 and interval["score"] == 2 * interval["passed_cases"]
    assert schedule["score"] == 16 and schedule["passed_cases"] == 2
    assert 0 < bug["passed_cases"] < 10 and bug["score"] == round(1.6 * bug["passed_cases"] + 2, 2)
    assert (state["score"], rules["score"]) == (18, 14)
    too_many = {"t3": {"bug_lines": tasks["t3"]["bug_lines"],
                      "patches": [{"line": i, "replace": "value = 0"} for i in range(2, 7)]}}
    assert grade_canary_response(bundle, _json(too_many))["total_score"] == 0


def test_untrusted_python_ast_and_watchdog():
    bundle = generate_canary_bundle("sandbox sample", 1)
    first, third = (bundle["tasks"][name] for name in ("t1", "t3"))
    name = first["fn_name"]
    for expression in ("import os", "open('outside')", "spans.__class__", "eval('1')", "global spans"):
        code = f"def {name}(spans):\n {expression}\n return []"
        assert not _validate_pure_python_ast(code)
        hacked = {"t1": code, "t3": {"bug_lines": third["bug_lines"], "patches": [
            {"line": 2, "replace": "history = (0).__class__"}
        ]}}
        assert grade_canary_response(bundle, _json(hacked))["total_score"] == 0
    hanging = {
        "t1": f"def {name}(spans):\n while True:\n  spans=[]",
        "t3": {"bug_lines": third["bug_lines"], "patches": [
            {"line": 2, "replace": "while True:"}, {"line": 3, "replace": "        totals = {}"},
        ]},
    }
    assert _validate_pure_python_ast(hanging["t1"])
    start = monotonic()
    zero = grade_canary_response(bundle, _json(hanging))
    assert zero["total_score"] == 0 and 3.7 <= monotonic() - start < 9


def _history(scores, now, *, provider="codex", effort="xhigh", kind="canary", excluded=False):
    model = "gpt-6.2-sol" if provider == "codex" else f"gemini-4-neon-{effort}"
    return [
        {"ts": (now - timedelta(days=len(scores) - index)).isoformat(), "provider": provider, "model": model,
         "effort": effort, "run_kind": kind, "total_score": score, "excluded": excluded, "status": "completed",
         "reasoning_tokens": 1000 if score >= 88 else 660, "latency_ms": 1000 if score >= 88 else 1400}
        for index, score in enumerate(scores)
    ]


def test_baseline_changes_tier_ruler_and_verdict():
    now = datetime(2026, 12, 2, tzinfo=timezone.utc)
    normal = _history([92, 92, 92, 92, 92, 87.4], now)
    assert evaluate_canary_history(normal, "codex", now_utc=now)["status"] == "healthy"
    warning = _history([92, 92, 92, 92, 81.88, 81.88], now)
    result = evaluate_canary_history(warning, "codex", now_utc=now)
    assert result["status"] == "watch" and math.isclose(result["degrade_pct"], -11)
    anchors = (_history([92], now, kind="calibration") + _history([73], now, kind="calibration", effort="medium")
               + _history([53], now, kind="calibration", effort="low"))
    drop = _history([91, 92, 93, 92, 92, 91, 93, 92, 72.5, 73.0, 72.5, 72.72], now)
    result = evaluate_canary_history(drop + anchors, "codex", now_utc=now)
    assert result == evaluate_canary_history(drop + anchors, "codex", now_utc=now)
    assert result["status"] == "confirmed_degraded" and result["bootstrap_upper_975"] < 0
    assert result["equivalent_tier"] == "约等效 Medium 档" and math.isclose(result["degrade_pct"], -21)
    assert math.isclose(result["retention_pct"], 79) and len(result["batch_degrade_pct"]) == 2
    assert result["reasoning_drop_30pct"] and result["latency_spike_30pct"]
    verdict = _verdict("codex", {"status": "behavior_anomaly", "expert_summary": "test"},
                       {"5h": {"remaining_pct": 23, "confidence": "observed", "shrinkage": {"status": "shrunk"}}}, {}, result)
    assert (verdict["tone"], verdict["badge"]) == ("bad", "🔴 确认真降智")
    assert "Medium" in verdict["headline"] and "23.0%" in verdict["headline"]
    one_batch = _history([92] * 8 + [92, 92, 50, 50], now)
    assert evaluate_canary_history(one_batch, "codex", now_utc=now)["status"] == "watch"
    poor = _history([92], now) + _history([0, 0], now, excluded=True)
    assert evaluate_canary_history(poor, "codex", now_utc=now)["status"] == "sample_quality_insufficient"

    agy = _history([73], now, provider="antigravity") + sum(
        (_history([score], now, provider="antigravity", effort=effort, kind="calibration")
         for effort, score in (("medium", 73), ("xhigh", 92), ("low", 50))), [],
    )
    matched = evaluate_canary_history(agy, "antigravity", now_utc=now, active_model="gemini-4-neon-xhigh", active_effort="xhigh")
    assert matched["status"] == "watch" and matched["equivalent_tier"] == "约等效 Medium 档"


_FAKE_CLI = """
import hashlib
import json
import pathlib
import sys
import time

cfg = json.loads(pathlib.Path(__file__).with_suffix(".json").read_text(encoding="utf-8"))
args = sys.argv[1:]
assert not list(pathlib.Path.cwd().iterdir())
if args[0] == "exec":
    assert args[:8] == ["exec","--json","--ephemeral","--ignore-user-config","--sandbox","read-only",
                       "--skip-git-repo-check","-m"]
    assert args[9] == "-c" and args[10].startswith('model_reasoning_effort="')
    assert args[11] == "-C" and pathlib.Path(args[12]).resolve() == pathlib.Path.cwd().resolve()
    assert args[13:] == ["-"]
    prompt = sys.stdin.buffer.read().decode("utf-8")
    messages = [{"type":"item.completed","item":{"type":"agent_message","text":cfg["response"]}},
                {"type":"turn.completed","usage":cfg["codex_usage"]}]
else:
    assert args[0] == "-p"
    assert args[2] == "--model" and args[3].startswith("gemini-4-neon-")
    assert args[4:10] == ["--agent","netpulse-canary","--disable-slash-commands","--output-format","stream-json","--print-timeout"]
    assert args[10].endswith("s") and len(args) == 11
    prompt = args[1]
    messages = [{"event":"result","result":{"status":"SUCCESS","response":cfg["response"] + "\\n","usage":cfg["agy_usage"]}}]
assert hashlib.sha256(prompt.encode("utf-8")).hexdigest() == cfg["prompt_sha"]
pathlib.Path(cfg["started"]).write_text("started", encoding="ascii")
sys.stderr.write(cfg["private"])
time.sleep(cfg["delay"])
for message in messages:
    print(json.dumps(message), flush=True)
"""


def _fake_cli(root, name, bundle, *, codex_usage=None, agy_usage=None, delay=0.0):
    script = root / (name + ".py")
    started = root / (name + ".started")
    config = {
        "response": _json(_perfect_answer(bundle, private=True)),
        "prompt_sha": hashlib.sha256(bundle["prompt_text"].encode()).hexdigest(),
        "codex_usage": codex_usage if codex_usage is not None else _CODEX_USAGE,
        "agy_usage": agy_usage if agy_usage is not None else _AGY_USAGE,
        "started": str(started), "delay": delay, "private": PRIVATE,
    }
    assert estimate_tokens(config["response"]) <= 400
    script.write_text(_FAKE_CLI, encoding="utf-8")
    script.with_suffix(".json").write_text(_json(config), encoding="utf-8")
    return script, started


def test_discovery_and_stream_shapes():
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        fake, _ = _fake_cli(root, "fake", generate_canary_bundle("local", 1))
        missing = root / "missing.exe"
        with patch.dict(os.environ, {"NETPULSE_CODEX_BIN": str(fake), "NETPULSE_AGY_BIN": str(fake)}):
            assert find_codex_binary() == find_agy_binary() == fake.resolve()
            assert find_codex_binary(missing) is None and find_agy_binary(missing) is None
        if os.name == "nt":
            target = root / "WindowsApps" / "OpenAI.Codex_1_x64" / "app" / "resources" / "codex.exe"
            target.parent.mkdir(parents=True)
            target.touch()
            agy_target = root / "local_appdata" / "agy" / "bin" / "agy.exe"
            agy_target.parent.mkdir(parents=True)
            agy_target.touch()
            with patch.dict(os.environ, {"ProgramFiles": str(root), "CODEX_HOME": str(root / "codex"),
                                         "LOCALAPPDATA": str(root / "local_appdata"), "PATH": ""}):
                assert find_codex_binary() == target.resolve()
                assert find_agy_binary() == agy_target.resolve()
    codex = parse_codex_exec_jsonl("not json\n" + '\n'.join(map(_json, (
        {"type": "agent_message", "text": "answer"}, {"type": "turn.completed", "usage": _CODEX_USAGE},
    ))))
    assert codex["response_text"] == "answer"
    assert codex["usage"] == {"uncached_input": 1200, "cached_input": 100, "output_tokens": 1850, "reasoning_tokens": 1450}
    agy = parse_agy_stream_json(_json({"type": "result", "result": {"text": "answer", "usage": _AGY_USAGE}}))
    assert agy == {**codex, "failed": False}
    agy_v15 = parse_agy_stream_json('\n'.join(map(_json, (
        {"event": "init", "init": {"tools": []}},
        {"event": "result", "result": {"status": "SUCCESS", "response": "answer\n",
                                       "usage": {"input_tokens": 1200, "cache_read_tokens": 100,
                                                 "output_tokens": 1850, "thinking_tokens": 1450}}},
    ))))
    assert agy_v15 == {**codex, "failed": False}
    agy_err = parse_agy_stream_json(_json({"event": "result", "result": {"status": "ERROR", "response": "",
                                                                         "usage": {"input_tokens": 0, "output_tokens": 0}}}))
    assert agy_err["failed"] is True and agy_err["response_text"] is None


def test_runners_timeout_budget_and_atomic_ledger():
    async def check(root):
        db = Database(root / "test.db")
        await db.init()
        try:
            secret, same = await asyncio.gather(db.get_or_create_canary_secret(), db.get_or_create_canary_secret())
            assert secret == same
            assert set(await asyncio.gather(db.next_canary_seq(), db.next_canary_seq())) == {1, 2}
            bundle = _private_bundle(secret, 1)
            fake, _ = _fake_cli(root, "shared", bundle)
            common = dict(effort="xhigh", bundle=bundle, batch_id=make_event_key("test_batch"), binary_override=fake)
            cx, cx_event = await execute_canary_run("codex", model="gpt-6.2-sol", **common)
            agy, agy_event = await execute_canary_run("antigravity", model="gemini-4-neon", **common)
            assert cx["status"] == agy["status"] == "completed", (cx["status"], agy["status"])
            assert cx["total_score"] == agy["total_score"] == 100
            assert cx["instance_id"] == agy["instance_id"] == bundle["instance_id"] and cx["run_seq"] == agy["run_seq"] == 1
            assert 0 < cx["api_usd"] < 0.05 and math.isclose(cx["api_usd"], (2*1200 + 0.10*100 + 10*1850)/1e6)
            assert 0 < agy["api_usd"] < 0.05 and math.isclose(agy["api_usd"], (3*1200 + 0.15*100 + 15*1850)/1e6)
            assert math.isclose(cx["codex_credits"], 25 * cx["api_usd"])
            assert cx_event["event_key"] == make_event_key("canary_usage", cx["run_id"])
            same_revisions = await asyncio.gather(*(db.save_canary_run(cx, cx_event) for _ in range(2)))
            assert sorted(same_revisions) == [(1, False), (1, True)]
            assert await db.save_canary_run(agy, agy_event) == (2, True)
            assert len(await db.get_usage_events()) == len(await db.get_canary_runs()) == 2

            missing, usage = await execute_canary_run(
                "antigravity", model="gemini-4-neon-xhigh",
                **{**common, "binary_override": root / "missing.exe"},
            )
            assert usage is None and missing["status"] == "cli_unavailable" and missing["excluded"]
            timeout, _ = _fake_cli(root, "hanging", bundle, delay=20)
            start = monotonic()
            timed, usage = await execute_canary_run(
                "codex", model="gpt-6.2-sol", timeout_sec=0.8, **{**common, "binary_override": timeout},
            )
            assert monotonic() - start < 4 and timed["status"] == "timeout" and timed["excluded"] and usage is None
            assert (root / "hanging.started").is_file()

            assert DEFAULT_TIMEOUT_SEC == 420.0 and DEFAULT_BUDGET_USD == 0.35 and DEFAULT_PREFLIGHT_BUDGET_USD == 0.05
            scheduler_defaults = MonitorScheduler(db)
            assert scheduler_defaults.canary_timeout_sec == 420.0 and scheduler_defaults.canary_budget_usd == 0.35

            xhigh_agy, _ = _fake_cli(
                root, "xhigh_agy", bundle,
                agy_usage={**_AGY_USAGE, "output_tokens": 10000, "thinking_tokens": 9000},
            )
            xhigh_run, xhigh_event = await execute_canary_run(
                "antigravity", model="gemini-4-neon",
                **{**common, "binary_override": xhigh_agy, "batch_id": make_event_key("xhigh_ok_batch")},
            )
            assert xhigh_run["status"] == "completed" and xhigh_run["total_score"] == 100
            assert 0.05 < xhigh_run["api_usd"] < DEFAULT_BUDGET_USD and xhigh_event is not None
            assert not xhigh_run["budget_exceeded"]

            excess, _ = _fake_cli(root, "overspend", bundle, codex_usage={**_CODEX_USAGE, "output_tokens": 40000})
            excessive, used = await execute_canary_run(
                "codex", model="gpt-6.2-sol",
                **{**common, "binary_override": excess, "batch_id": make_event_key("over_budget_batch")},
            )
            # Already-paid runs are graded and kept; going over the line only raises a flag.
            assert excessive["status"] == "completed" and excessive["total_score"] == 100
            assert excessive["budget_exceeded"] and not excessive["excluded"] and used["api_usd"] > DEFAULT_BUDGET_USD
            assert await db.save_canary_run(excessive, used) == (3, True)
            assert await db.save_canary_run(excessive, used) == (3, False)
            stored = next(row for row in await db.get_canary_runs() if row["run_id"] == excessive["run_id"])
            assert stored["budget_exceeded"] and stored["status"] == "completed" and not stored["excluded"]
            published = []
            assert not await db.write_dual_snapshot_if_current(2, lambda: published.append(2))
            assert await db.write_dual_snapshot_if_current(3, lambda: published.append(3))
            assert published == [3] and await db.bump_dual_monitor_revision_if_current(2) is None
            impossible, started = _fake_cli(root, "blocked", bundle)
            assert estimate_canary_cost_usd("codex", "gpt-6.2-astra", bundle["estimated_prompt_tokens"]) > DEFAULT_PREFLIGHT_BUDGET_USD
            blocked, usage = await execute_canary_run(
                "codex", model="gpt-6.2-astra", budget_usd=0.5, **{**common, "binary_override": impossible},
            )
            assert blocked["status"] == "budget_blocked" and blocked["excluded"] and usage is None and not started.exists()
            entries = await db.get_usage_events()
            assert len(entries) == 3 and all(row["role"] == "canary" for row in entries)
            assert math.isclose(sum(row["api_usd"] for row in entries), cx["api_usd"] + agy["api_usd"] + used["api_usd"])
        finally:
            await db.close()
        _assert_private_storage(root, secret)

    with tempfile.TemporaryDirectory() as folder:
        asyncio.run(check(Path(folder)))


def _assert_private_storage(root, secret):
    db_path = root / "test.db"
    with closing(sqlite3.connect(db_path)) as connection:
        dumped = "\n".join(connection.iterdump())
        stored = connection.execute("SELECT value FROM settings WHERE key = 'canary_hmac_secret'").fetchone()[0]
    assert stored == hashlib.sha256(bytes.fromhex(secret)).hexdigest()
    for raw in (dumped, db_path.read_bytes().decode("latin1")):
        assert PRIVATE not in raw and secret not in raw


def _setup_app(root):
    app = create_app(db_path=root / "test.db", start_scheduler=False)
    scheduler = app.state.scheduler
    scheduler.codex_dir = root / "codex"
    scheduler.agy_dir = root / "agy"
    scheduler.bridge_json_path = root / "bridge" / "dual_telemetry_latest.json"
    scheduler.canary_binary_overrides.update(codex=root / "absent-codex.exe", antigravity=root / "absent-agy.exe")
    return app, scheduler


def test_async_api_sse_privacy_and_cross_process_cooldown():
    async def check(root):
        app, scheduler = _setup_app(root)
        frames = []
        connected = asyncio.Event()
        completed = set()

        async def one_stream(scope, receive, send):
            if scope["path"] != "/api/stream":
                await app(scope, receive, send)
                return
            finished = False

            async def forward(message):
                nonlocal finished
                if finished:
                    return
                body = message.get("body", b"").decode("utf-8")
                if body.startswith("event: hello\n"):
                    connected.set()
                if body.startswith("event: "):
                    name, data = body.splitlines()[:2]
                    payload = json.loads(data.removeprefix("data: "))
                    frames.append((name.removeprefix("event: "), payload))
                    if name == "event: canary_run_update" and payload["status"] != "running":
                        completed.add(payload["provider"])
                        if len(completed) == 2:
                            message = {**message, "more_body": False}
                            finished = True
                await send(message)

            await app(scope, receive, forward)

        async with app.router.lifespan_context(app):
            assert not scheduler._tasks and not scheduler._canary_tasks
            assert "canary" not in inspect.getsource(MonitorScheduler.start)
            secret = await app.state.db.get_or_create_canary_secret()
            bundle = _private_bundle(secret, 1)
            fake, _ = _fake_cli(root, "async_cli", bundle, delay=0.55)
            scheduler.canary_binary_overrides.update(codex=fake, antigravity=fake)
            transport = httpx.ASGITransport(app=one_stream)
            async with httpx.AsyncClient(transport=transport, base_url="http://test", trust_env=False) as client:
                path = "/api/dual-monitor/canary-runs"
                invalid = await client.post(path, json={"provider": PRIVATE, "model": PRIVATE, "prompt": PRIVATE})
                assert invalid.status_code == 422 and PRIVATE not in invalid.text
                initial = (await client.get(path)).raise_for_status().json()
                assert initial["items"] == [] and all(initial["cli_available"].values())
                stream = asyncio.create_task(client.get("/api/stream"))
                try:
                    await asyncio.wait_for(connected.wait(), 5)
                    with patch("netpulse.scheduler.generate_canary_bundle", side_effect=_private_bundle):
                        accepted = await client.post(path, json={"provider": "both", "effort": "xhigh"})
                    assert accepted.status_code == 202 and accepted.json()["instance_id"] == bundle["instance_id"]
                    assert scheduler._canary_tasks
                    assert (await client.post(path, json={"provider": "codex"})).status_code == 409
                    other_db = Database(app.state.db.db_path)
                    await other_db.init()
                    try:
                        other = MonitorScheduler(other_db)
                        other.canary_binary_overrides.update(scheduler.canary_binary_overrides)
                        try:
                            await other.execute_canary_batch("codex")
                        except CanaryBusyError:
                            assert not other._canary_tasks
                        else:
                            raise AssertionError("Second scheduler acquired an in-flight provider")
                    finally:
                        await other_db.close()
                    wire = (await asyncio.wait_for(stream, 15)).raise_for_status().text
                    await asyncio.wait_for(asyncio.gather(*tuple(scheduler._canary_tasks)), 5)
                finally:
                    if not stream.done():
                        stream.cancel()
                        await asyncio.gather(stream, return_exceptions=True)
                assert sum(event == "canary_run_update" and data["status"] == "running" for event, data in frames) == 2
                assert sum(event == "canary_run_update" and data["status"] == "completed" for event, data in frames) == 2
                wire_snapshot = [data for event, data in frames if event == "dual_monitor_update"][-1]
                response = (await client.get("/api/dual-monitor/summary")).raise_for_status()
                public = response.json()
                file_text = scheduler.bridge_json_path.read_text(encoding="utf-8")
                assert public == wire_snapshot == json.loads(file_text)
                assert all(public[provider]["canary"]["latest_score"] == 100 for provider in completed)
                rows = (await client.get(path)).raise_for_status()
                assert len(rows.json()["items"]) == 2 and all(not value for value in rows.json()["running"].values())
                cooldown = await client.post(path, json={"provider": "codex"})
                assert cooldown.status_code == 429
                assert int(cooldown.headers["retry-after"]) == cooldown.json()["retry_after_sec"] > 0
                assert (await client.post(path, json={"provider": "codex", "run_kind": "calibration", "effort": "low"})).status_code == 429
                for surface in (wire, response.text, rows.text, file_text, cooldown.text):
                    assert PRIVATE not in surface and secret not in surface
            assert len(await app.state.db.get_usage_events()) == 2
        _assert_private_storage(root, secret)

        restarted, _ = _setup_app(root)
        async with restarted.router.lifespan_context(restarted):
            transport = httpx.ASGITransport(app=restarted)
            async with httpx.AsyncClient(transport=transport, base_url="http://test", trust_env=False) as client:
                before_retry = await client.post("/api/dual-monitor/canary-runs", json={"provider": "antigravity"})
                assert before_retry.status_code == 429

    with tempfile.TemporaryDirectory() as folder:
        asyncio.run(check(Path(folder)))


def test_shutdown_cancels_manual_cli_and_releases_reservation():
    async def check(root):
        app, scheduler = _setup_app(root)
        async with app.router.lifespan_context(app):
            secret = await app.state.db.get_or_create_canary_secret()
            bundle = generate_canary_bundle(secret, 1)
            fake, started = _fake_cli(root, "shutdown", bundle, delay=20)
            scheduler.canary_binary_overrides["codex"] = fake
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test", trust_env=False) as client:
                response = await client.post("/api/dual-monitor/canary-runs", json={"provider": "codex"})
                assert response.status_code == 202
                async with asyncio.timeout(5):
                    while not started.exists():
                        await asyncio.sleep(0.02)
                await asyncio.wait_for(scheduler.stop(), 6)
                run, = await app.state.db.get_canary_runs()
                assert run["status"] == "cancelled" and run["excluded"] and not scheduler._canary_tasks
                assert not await app.state.db.get_canary_reservations()
                assert not (await scheduler.get_canary_status())["running"]["canary_codex"]

    with tempfile.TemporaryDirectory() as folder:
        asyncio.run(check(Path(folder)))


def _rpc(method, ident=1, **params):
    msg = {"jsonrpc": "2.0", "method": method}
    if ident is not None:
        msg["id"] = ident
    if params:
        msg["params"] = params
    return msg


def test_mcp_handler_and_real_stdio():
    async def prepare(root):
        db = Database(root / "test.db")
        await db.init()
        try:
            secret = await db.get_or_create_canary_secret()
            ctx = BridgeMcpContext(db, root / "codex", root / "agy", root / "local" / "dual_telemetry_latest.json")
            assert await handle_jsonrpc_message(_rpc("notifications/initialized", None), ctx) is None
            pong = await handle_jsonrpc_message(_rpc("ping"), ctx)
            assert pong["result"] == {}
            invalid = await handle_jsonrpc_message(_rpc("tools/call", name="run_canary",
                                                       arguments={"provider": "codex", "model": PRIVATE}), ctx)
            assert invalid["error"]["code"] == -32602 and PRIVATE not in _json(invalid)
            return secret
        finally:
            await db.close()

    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        secret = asyncio.run(prepare(root))
        bundle = generate_canary_bundle(secret, 1)
        fake, _ = _fake_cli(root, "stdio", bundle)
        bridge = root / "local" / "dual_telemetry_latest.json"
        wire = "\n".join(map(_json, (
            _rpc("initialize", 1, protocolVersion="2024-11-05"), _rpc("notifications/initialized", None),
            _rpc("tools/list", 2), _rpc("tools/call", 3, name="get_dual_summary", arguments={"force_sync": True}),
            _rpc("tools/call", 4, name="run_canary", arguments={"provider": "codex", "effort": "xhigh",
                                                               "run_kind": "calibration"}),
            _rpc("tools/call", 5, name="get_dual_summary"),
            _rpc("tools/call", 6, name="run_canary", arguments={"provider": "codex"}),
            _rpc("tools/call", 7, name="unknown", arguments={}),
        ))) + "\n\n{\n"
        env = {**os.environ, "NETPULSE_CODEX_BIN": str(fake), "NETPULSE_AGY_BIN": str(root / "absent.exe"),
               "PYTHONDONTWRITEBYTECODE": "1"}
        child = subprocess.run(
            [sys.executable, "-m", "netpulse.bridge_mcp", "--db", str(root / "test.db"), "--codex-dir",
             str(root / "codex"), "--agy-dir", str(root / "agy"), "--bridge-json", str(bridge)],
            input=wire, capture_output=True, text=True, encoding="utf-8", env=env, check=False, timeout=25,
            cwd=Path(__file__).resolve().parent.parent,
        )
        assert child.returncode == 0, child.stderr
        replies = {row["id"]: row for row in map(json.loads, child.stdout.splitlines())}
        assert len(child.stdout.splitlines()) == len(replies) == 8
        assert replies[1]["result"]["protocolVersion"] == "2024-11-05"
        assert [tool["name"] for tool in replies[2]["result"]["tools"]] == ["get_dual_summary", "run_canary"]
        assert all(tool["inputSchema"]["additionalProperties"] is False for tool in replies[2]["result"]["tools"])
        for ident in (3, 4, 5, 6):
            result = replies[ident]["result"]
            assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
        run, = replies[4]["result"]["structuredContent"]["runs"]
        assert run["status"] == "completed" and run["total_score"] == 100 and run["run_kind"] == "calibration"
        summary = replies[5]["result"]["structuredContent"]
        assert summary == json.loads(bridge.read_text(encoding="utf-8"))
        assert summary["codex"]["canary"]["tier_anchors"]["xhigh"] == 100
        assert summary["antigravity"]["canary"]["cli_available"] is False
        assert replies[6]["result"]["isError"] and replies[6]["result"]["structuredContent"]["retry_after_sec"] > 0
        assert replies[7]["error"]["code"] == -32602 and replies[None]["error"]["code"] == -32700
        assert PRIVATE not in child.stdout and PRIVATE not in child.stderr and secret not in child.stdout
        _assert_private_storage(root, secret)


def test_live_cli_quota_sync_and_tsv_parser():
    now = datetime(2026, 12, 2, 5, 0, 0, tzinfo=timezone.utc)
    tsv = (
        "Gemini Models\tWeekly Limit Remaining\t55%\t2026-12-08T07:55:47Z\n"
        "Gemini Models\tFive Hour Limit Remaining\t35%\t2026-12-02T07:52:33Z\n"
        "Claude and GPT models\tWeekly Limit Remaining\t85%\t2026-12-02T09:40:00Z\n"
        "Claude and GPT models\tFive Hour Limit Remaining\t100%\t1970-01-01T00:00:00Z\n"
    )
    rows = parse_agy_usage_all(tsv, now_utc=now)
    assert [row["window_type"] for row in rows] == ["5h", "weekly"]
    assert rows[0]["remaining_pct"] == 35.0 and 172.0 <= rows[0]["minutes_to_reset"] <= 173.0
    assert rows[1]["remaining_pct"] == 55.0 and 8815.0 <= rows[1]["minutes_to_reset"] <= 8816.0
    unused_rows = parse_agy_usage_all("Gemini Models\tFive Hour Limit Remaining\t100%\t1970-01-01T00:00:00Z\n", now_utc=now)
    assert unused_rows[0]["remaining_pct"] == 100.0 and unused_rows[0]["minutes_to_reset"] is None

    async def check(root):
        future_5h = (datetime.now(timezone.utc) + timedelta(hours=2, minutes=30)).replace(microsecond=0)
        future_wk = (datetime.now(timezone.utc) + timedelta(days=5)).replace(microsecond=0)
        fake_agy = root / "fake_agy_usage.py"
        fake_agy.write_text(
            "import sys\n"
            "assert sys.argv[1:3] == ['-p', '/usage']\n"
            f"print('Gemini Models\\tWeekly Limit Remaining\\t55%\\t{future_wk.isoformat()}')\n"
            f"print('Gemini Models\\tFive Hour Limit Remaining\\t35%\\t{future_5h.isoformat()}')\n",
            encoding="utf-8",
        )
        fake_codex = root / "fake_codex_app.py"
        fake_codex.write_text(
            "import json, sys\n"
            "assert sys.argv[1] == 'app-server'\n"
            "for line in sys.stdin:\n"
            "    msg = json.loads(line)\n"
            "    if msg.get('id') == 1:\n"
            "        print(json.dumps({'id': 1, 'result': {'codexHome': 'tmp'}}), flush=True)\n"
            "    elif msg.get('id') == 2:\n"
            "        print(json.dumps({'id': 2, 'result': {\n"
            f"            'accountId': '{PRIVATE}',\n"
            "            'rateLimitsByLimitId': {'codex': {\n"
            "                'limitId': 'codex', 'planType': 'plus',\n"
            f"                'primary': {{'usedPercent': 0, 'windowDurationMins': 300, 'resetsAt': {int(future_5h.timestamp())}}},\n"
            f"                'secondary': {{'usedPercent': 0, 'windowDurationMins': 10080, 'resetsAt': {int(future_wk.timestamp())}}},\n"
            "                'credits': {'hasCredits': False, 'unlimited': False, 'balance': '0'}\n"
            "            }}\n"
            "        }}), flush=True)\n"
            "        break\n",
            encoding="utf-8",
        )
        direct_agy = try_read_local_agy_usage(root / "empty_agy", agy_bin=fake_agy)
        assert direct_agy["supported"] and len(direct_agy["readings"]) == 2
        direct_codex = read_live_codex_rate_limits(fake_codex)
        assert direct_codex["supported"] and len(direct_codex["observations"]) == 2
        assert PRIVATE not in _json(direct_codex)

        app, scheduler = _setup_app(root)
        scheduler.canary_binary_overrides.update(codex=fake_codex, antigravity=fake_agy)
        async with app.router.lifespan_context(app):
            stale_ts = (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat()
            await app.state.db.commit_telemetry_batch([], [], [{
                "idempotency_key": "stale-100", "provider": "codex", "window_type": "5h", "limit_id": "codex",
                "window_minutes": 300, "observed_at": stale_ts, "resets_at": future_5h.isoformat(),
                "used_pct": 100.0, "remaining_pct": 0.0, "source": "codex_rate_limits", "plan_type": "plus", "meta": {},
            }])
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test", trust_env=False) as client:
                agy_res = (await client.post("/api/dual-monitor/agy/sync-quota", json={"mode": "auto"})).raise_for_status().json()
                assert agy_res["ok"] and agy_res["synced_windows"] == 2
                assert agy_res["summary"]["antigravity"]["quota"]["5h"]["estimated_remaining_pct"] == 35.0
                assert agy_res["summary"]["antigravity"]["quota"]["weekly"]["estimated_remaining_pct"] == 55.0

                cx_res = (await client.post("/api/dual-monitor/codex/sync-quota")).raise_for_status().json()
                assert cx_res["ok"] and cx_res["synced_windows"] == 2
                assert cx_res["summary"]["codex"]["quota"]["5h"]["remaining_pct"] == 100.0
                assert cx_res["summary"]["codex"]["quota"]["5h"]["source"] == "codex_app_server"
                assert cx_res["summary"]["codex"]["quota"]["weekly"]["remaining_pct"] == 100.0
                assert PRIVATE not in _json(cx_res)

    with tempfile.TemporaryDirectory() as folder:
        asyncio.run(check(Path(folder)))


def run_p2_tests():
    cases = (
        test_shared_seeds_task_invariants_and_prompt_budget, test_full_partial_and_zero_scores,
        test_untrusted_python_ast_and_watchdog, test_baseline_changes_tier_ruler_and_verdict,
        test_discovery_and_stream_shapes, test_runners_timeout_budget_and_atomic_ledger,
        test_async_api_sse_privacy_and_cross_process_cooldown, test_shutdown_cancels_manual_cli_and_releases_reservation,
        test_mcp_handler_and_real_stdio, test_live_cli_quota_sync_and_tsv_parser,
    )
    with (patch("netpulse.db.detect_windows_system_proxy", return_value={"enabled": False, "proxy_url": ""}),
          patch.object(httpx.AsyncHTTPTransport, "handle_async_request", side_effect=AssertionError("Outbound HTTP"))):
        for case in cases:
            case()
    print(f"ALL DUAL MONITOR P2 TESTS PASSED ({len(cases)} tests)")


if __name__ == "__main__":
    run_p2_tests()
