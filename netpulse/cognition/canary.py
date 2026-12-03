"""Seeded programming tasks, local graders, and canary history evaluation."""

import ast
import hashlib
import hmac
import json
import math
import os
import random
import re
import subprocess
import sys
import tempfile
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from statistics import mean, median
from typing import Any

from ..telemetry import as_utc, effort_id, iso_utc, model_id, number

SUITE_VERSION = "np-canary-v2.1"
DEFAULT_PREFLIGHT_BUDGET_USD = 0.05
DEFAULT_BUDGET_USD = 0.35
DEFAULT_TIMEOUT_SEC = 420.0
DEFAULT_COOLDOWN_SEC = 300
MAX_PROMPT_TOKENS = 1500
MAX_VISIBLE_TOKENS = 1200
MAX_RESPONSE_PARSE_TOKENS = 1600
PROVIDERS = ("codex", "antigravity")
RUN_KINDS = ("canary", "calibration")
CANARY_EFFORTS = ("xhigh", "high", "medium", "low")
TASK_META = (
    ("t1", "边界算法", 20), ("t2", "多约束推演", 20), ("t3", "找 Bug 补丁", 20),
    ("t4", "状态机追踪", 20), ("t5", "严遵规则", 20),
)
CLI_HINTS = {
    "codex": "未找到 Codex CLI，请安装或设置 NETPULSE_CODEX_BIN 指向可执行文件。",
    "antigravity": "未找到独立 agy CLI。安装后可把 NETPULSE_AGY_BIN 指向 agy 可执行文件。",
}
BLOCKED_STATUSES = ("budget_blocked", "cli_unavailable")
RUN_STATUSES = frozenset({
    "completed", *BLOCKED_STATUSES, "budget_exceeded", "timeout", "cli_failed",
    "invalid_response", "usage_unavailable", "cancelled", "internal_error",
})
ERROR_CODES = (RUN_STATUSES - {"completed"}) | {"model_unpriced", "response_too_long"}
_TIER_LABELS = {"max": "Max", "xhigh": "XHigh", "high": "High", "medium": "Medium", "low": "Low"}


def derive_task_seed(secret: str | bytes, suite_version: str, run_seq: int, family: str) -> tuple[int, str]:
    key = secret.encode("utf-8") if isinstance(secret, str) else secret
    digest = hmac.new(key, f"{suite_version}|{run_seq}|{family}".encode("utf-8"), hashlib.sha256).digest()
    return int.from_bytes(digest[:8], "big"), digest.hex()[:16]


def estimate_tokens(text: str) -> int:
    return math.ceil(len(text) / 3.6)


def _compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _interval_reference(spans: list, prefer_high: bool) -> list:
    cells = {}
    sign = 1 if prefer_high else -1
    for lo, hi, lc, rc, priority, value in spans:
        rank = (priority, sign * value)
        for cell in range(2 * lo + (not lc), 2 * hi + rc):
            if cell not in cells or rank > cells[cell]:
                cells[cell] = rank
    runs = []
    for cell in sorted(cells):
        value = sign * cells[cell][1]
        if runs and cell == runs[-1][1] + 1 and value == runs[-1][2]:
            runs[-1][1] = cell
        else:
            runs.append([cell, cell, value])
    return [[left // 2, (right + 1) // 2, left % 2 == 0, right % 2 == 0, value]
            for left, right, value in runs]


def _interval_task(rng: random.Random, suffix: str) -> tuple[dict, str]:
    name = rng.choice(("merge_windows", "resolve_slots", "compact_spans")) + "_" + suffix[:4]
    prefer_high = bool(rng.randrange(2))
    offset = rng.randrange(-13, -4)
    a, b, c = rng.sample(range(-8, 22), 3)
    shapes = [
        [[1, 1, False, True, 1, a], [4, 2, True, True, 2, b]],
        [[-3, 3, True, True, 1, a], [0, 0, True, True, 2, b]],
        [[-9, -3, False, True, 2, a], [-5, -1, True, False, 3, b]],
        [[-2, 0, True, False, 1, a], [0, 4, True, False, 1, a]],
        [[0, 3, True, True, 2, a], [1, 4, True, False, 2, b]],
        [[-8, 7, True, False, 1, a], [-4, 4, False, True, 2, b], [-2, 2, True, True, 3, c]],
        [[0, 5, True, True, 3, a]] * 3,
        [[-2, 0, False, False, 3, a], [0, 2, False, False, 3, a], [2, 2, True, True, 4, b]],
        [[4, 9, False, True, 2, b], [-1, 0, True, True, 3, c], [-4, 5, True, False, 1, a]],
        [[j - rng.randrange(1, 6), j + rng.randrange(1, 7), bool(j % 2), bool(j % 3),
          rng.randrange(4), rng.choice((a, b, c))] for j in range(-9, 10)],
    ]
    cases = []
    for shape in shapes:
        spans = [[start + offset, end + offset, lc, rc, priority, value]
                 for start, end, lc, rc, priority, value in shape]
        cases.append(([spans], _interval_reference(spans, prefer_high)))
    tie = "higher" if prefer_high else "lower"
    instruction = (
        f't1 is source for def {name}(spans). Each [start,end,leftClosed,rightClosed,priority,value] '
        f'uses integer endpoints, priority, and value on the real line with boolean closures. Drop reversed/empty spans, keep closed points. '
        f'At overlap use highest priority, then {tie} value. Merge consecutive equal-value coverage whenever no point '
        f'is missing. Return [start,end,leftClosed,rightClosed,value] rows sorted by (start,not leftClosed,end,rightClosed). '
        f'Inputs are tiny (at most 20 spans, coordinates within -40..40), so plain brute force is fine.'
    )
    return {"fn_name": name, "prefer_high": prefer_high, "cases": cases}, instruction


def _can_append(job: tuple, schedule: list[str], used: int, task: dict, by_id: dict) -> bool:
    ident, duration, _, deps, conflicts, group = job
    return (ident not in schedule and used + duration <= task["max_time"]
            and all(dep in schedule for dep in deps)
            and all(other not in conflicts and ident not in by_id[other][4] for other in schedule)
            and (not group or all(by_id[other][5] != group for other in schedule[-task["gap"]:])))


def _schedule_score(task: dict, schedule: Any) -> int | None:
    if not isinstance(schedule, list):
        return None
    by_id = {job[0]: job for job in task["jobs"]}
    used = score = 0
    selected = []
    for ident in schedule:
        if not isinstance(ident, str) or ident not in by_id or not _can_append(
            by_id[ident], selected, used, task, by_id,
        ):
            return None
        selected.append(ident)
        used += by_id[ident][1]
        score += by_id[ident][2]
    return score


def _solve_schedule(task: dict) -> tuple[int, list[str], int]:
    by_id = {job[0]: job for job in task["jobs"]}
    best_score = -1
    best_schedule = []
    ties = 0

    def search(schedule: list[str], used: int, score: int) -> None:
        nonlocal best_score, best_schedule, ties
        if score > best_score:
            best_score, best_schedule, ties = score, schedule, 1
        elif score == best_score:
            best_schedule = min(best_schedule, schedule)
            ties += 1
        for job in task["jobs"]:
            if _can_append(job, schedule, used, task, by_id):
                search([*schedule, job[0]], used + job[1], score + job[2])

    search([], 0, 0)
    return best_score, best_schedule, ties


def _greedy_score(task: dict, by_density: bool) -> int:
    by_id = {job[0]: job for job in task["jobs"]}
    order = sorted(task["jobs"], key=lambda job: (-(job[2] / job[1] if by_density else job[2]), job[0]))
    schedule, used = [], 0
    while next_job := next((job for job in order if _can_append(job, schedule, used, task, by_id)), None):
        schedule.append(next_job[0])
        used += next_job[1]
    return sum(by_id[ident][2] for ident in schedule)


def _schedule_task(rng: random.Random) -> tuple[dict, str]:
    for _ in range(64):
        start, review, release, prep, audit, shortcut, extra = rng.sample("ABCDEFGJKLMNPQRSTUVWX", 7)
        first, second = rng.sample("hjkmpqr", 2)
        jobs = [
            (start, 2, rng.randint(2, 3), "", "", first),
            (review, 2, rng.randint(4, 5), start, "", ""),
            (release, 2, rng.randint(5, 7), review, "", first),
            (prep, 1, rng.randint(2, 4), "", "", second),
            (audit, 2, rng.randint(4, 5), prep, "", second),
            (shortcut, 2, rng.randint(9, 10), "", start + prep, ""),
        ]
        if rng.randrange(2):
            jobs.append((extra, rng.randint(1, 2), rng.randint(1, 2), "", "", second))
        rng.shuffle(jobs)
        task = {"jobs": jobs, "max_time": 9, "gap": rng.randint(1, 2)}
        best, schedule, ties = _solve_schedule(task)
        if ties >= 2 and best > max(_greedy_score(task, False), _greedy_score(task, True)):
            task.update(best_score=best, best_schedule=schedule, optimal_count=ties)
            instruction = (
                't2={"schedule":[ids],"total_score":integer}. Schedule some jobs [id,time,reward,deps,conflicts,group]: '
                f'{_compact(jobs)}. IDs in deps must precede; conflicts ban the pair; no repeated IDs; '
                f'time <= {task["max_time"]}; same nonempty group needs {task["gap"]} intervening jobs. '
                'Maximize reward, breaking ties by lexicographically smallest ID sequence.'
            )
            return task, instruction
    raise RuntimeError("Could not generate a schedulable task")


def _patch_reference(records: list, width: int, limit: int) -> list[bool]:
    accepted = []
    history = defaultdict(list)
    for stamp, bucket, units in records:
        used = sum(count for time, count in history[bucket] if time > stamp - width)
        allowed = 0 < units <= limit - used
        if allowed:
            history[bucket].append((stamp, units))
        accepted.append(allowed)
    return accepted


def _patch_source_passes(lines: list[str], name: str, cases: list) -> int:
    # The source here is exclusively the fixed template with generated identifiers.
    scope: dict[str, Any] = {"__builtins__": {}}
    exec(compile("\n".join(lines), "<template>", "exec"), scope)
    return sum(scope[name](*args) == expected for args, expected in cases)


def _patch_task(rng: random.Random, suffix: str) -> tuple[dict, str]:
    name = rng.choice(("admit_batches", "reserve_credits", "accept_load")) + "_" + suffix[:4]
    stamp = rng.choice(("stamp", "tick", "minute"))
    bucket = rng.choice(("lane", "depot", "team"))
    units = rng.choice(("units", "load", "qty"))
    reserve = rng.randint(1, 5)
    fixed = f"""def {name}(rows, width, limit):
    history = {{}}
    totals = {{}}
    accepted = []
    for {stamp}, {bucket}, {units} in rows:
        if {units} <= 0:
            accepted.append(False)
            continue
        if {bucket} not in history:
            history[{bucket}] = []
            totals[{bucket}] = 0
        active = history[{bucket}]
        used = totals[{bucket}]
        while active and active[0][0] + width <= {stamp}:
            _, prior = active.pop(0)
            used -= prior
        if not active:
            used = 0
        totals[{bucket}] = used
        if {units} > limit - {reserve} - used:
            accepted.append(False)
            continue
        active.append(({stamp}, {units}))
        totals[{bucket}] += {units}
        accepted.append(True)
    return accepted""".splitlines()
    lines = fixed.copy()
    bug_lines = [14, 18]
    lines[13] = fixed[13].replace("<=", "<")
    lines[17] = f"            used = totals[{bucket}]"
    width = rng.randint(3, 9)
    cap = rng.randint(6, 12)
    half = cap // 2
    a, b = rng.sample("wxyz", 2)
    streams = [
        [],
        [[0, a, 0], [1, a, -1], [1, a, cap]],
        [[0, a, cap], [0, a, 1], [1, a, 1]],
        [[0, a, cap], [width, a, cap]],
        [[0, a, cap], [width + 1, a, cap]],
        [[0, a, half], [1, a, 1], [width, a, cap - 1]],
        [[0, a, cap], [1, b, cap], [2, a, 1]],
        [[0, a, cap + 1], [1, a, cap], [2, a, 2]],
        [[0, a, cap], [width, b, cap], [width + 1, a, cap], [width + 2, b, 1]],
        [[j, rng.choice((a, b)), rng.randint(1, cap)] for j in range(15)],
    ]
    cases = [([rows, width, cap + reserve], _patch_reference(rows, width, cap)) for rows in streams]
    one = lines.copy()
    one[13] = fixed[13]
    two = lines.copy()
    two[17] = fixed[17]
    if (_patch_source_passes(fixed, name, cases) != 10 or _patch_source_passes(lines, name, cases) > 8
            or any(not 0 < _patch_source_passes(variant, name, cases) < 10 for variant in (one, two))):
        raise RuntimeError("Invalid patch task")
    instruction = (
        't3={"bug_lines":[two 1-based numbers],"patches":[{"line":n,"replace":"one line"}]}. '
        'At most 4 replacement lines; omitted indentation inherits the original. Rows [time,key,units] are sorted. '
        f'Accept positive demand only if same-key accepted units with time > now-width plus demand fit limit-{reserve}. '
        'Return one boolean per row. Fix this code:\n'
        + "\n".join(f"{index}|{line}" for index, line in enumerate(lines, 1))
    )
    return {"fn_name": name, "lines": lines, "fixed_lines": fixed, "bug_lines": bug_lines, "cases": cases}, instruction


def _state_reference(events: list, balance: int, mid_k: int) -> dict:
    holder, expires = None, 0
    seen, rolled = set(), set()
    charges = {}
    applied = duplicate = rejected = preempt = 0
    mid_balance, mid_holder = balance, None
    for index, (_, (eid, stamp, op, actor, arg)) in enumerate(
        sorted(enumerate(events), key=lambda row: (row[1][1], row[0])), 1,
    ):
        if eid in seen:
            duplicate += 1
        else:
            seen.add(eid)
            expired = holder is not None and expires <= stamp
            if expired:
                holder = None
            if op == "L" and holder is None:
                holder, expires = actor, stamp + arg
                preempt += expired
                applied += 1
            elif op == "R" and actor == holder:
                holder = None
                applied += 1
            elif op == "C" and actor == holder and arg <= balance:
                balance -= arg
                charges[eid] = (actor, arg)
                applied += 1
            elif op == "U" and actor == holder and arg in charges and arg not in rolled and charges[arg][0] == actor:
                balance += charges[arg][1]
                rolled.add(arg)
                applied += 1
            else:
                rejected += 1
        if index == mid_k:
            mid_balance, mid_holder = balance, holder
    return {
        "status": "held" if holder else "free", "active_holder": holder, "balance": balance,
        "applied_count": applied, "duplicate_count": duplicate, "rejected_count": rejected, "preempt_count": preempt,
        "rolled_back_eids": sorted(rolled), "mid_checkpoint_balance": mid_balance, "mid_checkpoint_holder": mid_holder,
    }


def _state_task(rng: random.Random) -> tuple[dict, str]:
    ids = rng.sample(range(10, 90), 13)
    a, b, c = rng.sample("ABCDFG", 3)
    t = rng.randrange(1, 7)
    start_balance = rng.randrange(12, 24)
    debit_a, debit_b = rng.sample(range(2, 9), 2)
    events = [
        [ids[0], t, "L", a, 5], [ids[1], t+1, "C", a, debit_a],
        [ids[2], t+2, "L", b, 5], [ids[3], t+3, "U", a, ids[1]],
        [ids[4], t+4, "U", a, ids[1]], [ids[5], t+5, "L", b, 5],
        [ids[6], t+6, "C", b, debit_b], [ids[7], t+6, "C", b, start_balance + 1],
        [ids[8], t+7, "C", c, 1], [ids[9], t+8, "U", b, ids[6]],
        [ids[10], t+9, "R", b, 0], [ids[11], t+10, "L", c, 4], [ids[12], t+11, "C", c, 2],
    ]
    events.extend((events[1].copy(), events[6].copy()))
    rng.shuffle(events)
    mid_k = rng.randrange(6, 11)
    expected = _state_reference(events, start_balance, mid_k)
    instruction = (
        f't4: start balance={start_balance}, holder=null. Process rows [eid,ts,op,actor,arg] '
        f'{_compact(events)} sorted by (ts,arrival index). Count repeat eids and skip their effects. '
        'Before a first-seen event, clear an expired lease (expiry<=ts). '
        'L claims a free lease until ts+arg; count preemption if L replaced an expired holder now. '
        'R releases, C spends arg if affordable, U undoes that actor’s successful C eid=arg once. R/C/U require the holder. '
        'Count successful actions as applied and other first-seen actions as rejected. '
        f'Return {",".join(expected)}. status is held/free; sort undo IDs. Mid fields follow event {mid_k}, counting duplicates.'
    )
    return {"events": events, "start_balance": start_balance, "mid_k": mid_k, "expected": expected}, instruction


def _rules_task(rng: random.Random) -> tuple[dict, str]:
    body, rank, note = rng.choice((("job", "level", "note"), ("batch", "rank", "memo"), ("slot", "tier", "hint")))
    prefix = rng.choice(("op", "qm", "rt", "sw"))
    mode = rng.choice(("live", "ready", "apply"))
    entries = rng.sample(range(2, 20), 5)
    removed = entries[0]
    entries.append(entries[2])
    rng.shuffle(entries)
    ids = sorted(set(entries) - {removed})
    mod = rng.randrange(7, 18)
    checksum = sum(ids) % mod
    level = rng.randrange(2, 6)
    expected = {"mode": mode, body: {rank: level, "ids": ids, "sum": checksum, "tag": f"{prefix}{checksum:02d}"}}
    instruction = (
        f't5 rules, higher number wins: 1 raw JSON only. 2 object has mode and {body} object; mode defaults to test. '
        f'3 {body} defaults {rank}=1 and {note}=null. 4 ids are sorted unique integers of {_compact(entries)} without {removed}. '
        f'5 sum is sum(ids) modulo {mod}; tag is "{prefix}" plus sum as two digits. '
        f'6 mode is "{mode}" and {rank}={level}. 7 omit {note} in this mode. '
        f'8 exact outer keys mode,{body}; exact inner keys {rank},ids,sum,tag.'
    )
    return {"body": body, "rank": rank, "omit": note, "expected": expected}, instruction


def generate_canary_bundle(secret: str | bytes, run_seq: int, suite_version: str = SUITE_VERSION) -> dict[str, Any]:
    if type(run_seq) is not int or run_seq < 1:
        raise ValueError("Invalid run sequence")
    _, instance = derive_task_seed(secret, suite_version, run_seq, "bundle")
    domains = ("Dispatch maintenance", "Warehouse automation", "Support scheduling", "Delivery operations",
               "Inventory controls", "Billing operations")
    rotation, _ = derive_task_seed(secret, suite_version, 0, "domain")
    prompts = [
        f'{domains[(rotation + run_seq) % len(domains)]} small fixes. Return one raw JSON object with keys t1,t2,t3,t4,t5, '
        f'no fences or prose, at most {MAX_VISIBLE_TOKENS} visible tokens. Put concise Python source in a JSON string; '
        'code may use builtins only (no import, global, or nonlocal).'
    ]
    tasks = {}
    for (ident, _, _), generator in zip(TASK_META, (
        _interval_task, _schedule_task, _patch_task, _state_task, _rules_task,
    )):
        seed, signature = derive_task_seed(secret, suite_version, run_seq, ident)
        rng = random.Random(seed)
        task, instruction = generator(rng, signature) if ident in ("t1", "t3") else generator(rng)
        tasks[ident] = task
        prompts.append(instruction)
    prompt = "\n".join(prompts)
    count = estimate_tokens(prompt)
    if count > MAX_PROMPT_TOKENS:
        raise RuntimeError("Prompt token budget exceeded")
    return {"suite_version": suite_version, "run_seq": run_seq, "instance_id": instance,
            "tasks": tasks, "prompt_text": prompt, "estimated_prompt_tokens": count}


_AST_NODES = (
    ast.Module, ast.FunctionDef, ast.arguments, ast.arg, ast.Return, ast.Assign, ast.AnnAssign, ast.AugAssign,
    ast.If, ast.IfExp, ast.For, ast.While, ast.Break, ast.Continue, ast.Expr, ast.Pass, ast.NamedExpr,
    ast.Name, ast.Load, ast.Store, ast.Constant, ast.List, ast.Tuple, ast.Dict, ast.Set, ast.Subscript, ast.Slice,
    ast.Call, ast.keyword, ast.Attribute, ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp,
    ast.comprehension, ast.UnaryOp, ast.UAdd, ast.USub, ast.Not, ast.BinOp,
    ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.BitAnd, ast.BitOr, ast.BitXor,
    ast.BoolOp, ast.And, ast.Or, ast.Compare, ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE,
    ast.In, ast.NotIn, ast.Is, ast.IsNot, ast.Starred,
)
_METHODS = {
    "append", "extend", "pop", "insert", "sort", "reverse", "count", "index", "clear", "copy",
    "add", "discard", "remove", "update", "get", "keys", "values", "items", "setdefault",
}
_FORBIDDEN_NAMES = {
    "open", "eval", "exec", "compile", "getattr", "setattr", "delattr", "globals", "locals",
    "vars", "input", "breakpoint", "dir", "help", "memoryview", "type", "super",
}
_BUILTINS = ("abs", "all", "any", "bool", "dict", "enumerate", "filter", "float", "int", "iter", "len", "list",
             "map", "max", "min", "next", "range", "reversed", "round", "set", "sorted", "str", "sum", "tuple",
             "zip", "isinstance")


def _validate_pure_python_ast(code: str, fn_name: str | None = None) -> bool:
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError):
        return False
    if len(tree.body) != 1 or not isinstance(function := tree.body[0], ast.FunctionDef):
        return False
    if fn_name is not None and function.name != fn_name:
        return False
    for node in ast.walk(tree):
        if type(node) not in _AST_NODES:
            return False
        if isinstance(node, ast.Attribute) and (node.attr not in _METHODS or not isinstance(node.ctx, ast.Load)):
            return False
        if isinstance(node, (ast.Name, ast.arg, ast.FunctionDef)):
            name = node.id if isinstance(node, ast.Name) else node.arg if isinstance(node, ast.arg) else node.name
            if name.startswith("__") or name in _FORBIDDEN_NAMES:
                return False
        if isinstance(node, ast.FunctionDef) and (node.decorator_list or getattr(node, "type_params", ())):
            return False
        if isinstance(node, ast.Constant) and type(node.value) not in (int, float, bool, str, type(None)):
            return False
    return True


_GRADER = """
import builtins, json, os, sys

if os.name == "posix":
    import resource
    resource.setrlimit(resource.RLIMIT_AS, (134217728, 134217728))
elif os.name == "nt":
    import ctypes as c
    from ctypes.wintypes import DWORD, HANDLE

    class Basic(c.Structure):
        _fields_ = [("time", c.c_int64 * 2), ("flags", DWORD), ("working", c.c_size_t * 2),
                    ("active", DWORD), ("affinity", c.c_size_t), ("priority", DWORD), ("schedule", DWORD)]

    class Limits(c.Structure):
        _fields_ = [("basic", Basic), ("io", c.c_uint64 * 6), ("process_memory", c.c_size_t),
                    ("job_memory", c.c_size_t), ("peaks", c.c_size_t * 2)]

    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = HANDLE
    kernel.GetCurrentProcess.restype = HANDLE
    kernel.SetInformationJobObject.argtypes = (HANDLE, c.c_int, c.c_void_p, DWORD)
    kernel.AssignProcessToJobObject.argtypes = (HANDLE, HANDLE)
    job = kernel.CreateJobObjectW(None, None)
    limits = Limits()
    limits.basic.flags = 0x100
    limits.process_memory = 134217728
    if job and kernel.SetInformationJobObject(job, 9, c.byref(limits), c.sizeof(limits)):
        kernel.AssignProcessToJobObject(job, kernel.GetCurrentProcess())

def same(value, expected):
    if type(value) is not type(expected):
        return False
    if isinstance(expected, list):
        return len(value) == len(expected) and all(same(a, b) for a, b in zip(value, expected))
    return value == expected

payload = json.loads(sys.stdin.buffer.read())
code = compile(payload["code"], "<answer>", "exec")
allowed = {name: getattr(builtins, name) for name in payload["builtins"]}
count = 0
for args, expected in payload["cases"]:
    try:
        scope = {"__builtins__": allowed}
        exec(code, scope)
        count += same(scope[payload["name"]](*args), expected)
    except Exception:
        continue
print(count)
"""


def _run_python_tests(code: str, task: dict) -> int | None:
    if not _validate_pure_python_ast(code, task["fn_name"]):
        return None
    inputs = _compact({"code": code, "name": task["fn_name"], "cases": task["cases"], "builtins": _BUILTINS})
    with tempfile.TemporaryDirectory(prefix="netpulse-grade-") as folder:
        env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR") if key in os.environ}
        env.update(TEMP=folder, TMP=folder, TMPDIR=folder)
        try:
            child = subprocess.run(
                [sys.executable, "-I", "-S", "-c", _GRADER], input=inputs.encode("utf-8"),
                capture_output=True, cwd=folder, env=env, check=False, timeout=2.0,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
    output = child.stdout.strip()
    if child.returncode != 0 or not re.fullmatch(rb"[0-9]|10", output):
        return None
    return int(output)


def _grade_schedule(task: dict, answer: Any) -> tuple[float, int, int]:
    if not isinstance(answer, dict):
        return 0, 0, 3
    schedule = answer.get("schedule")
    score, claimed = _schedule_score(task, schedule), answer.get("total_score")
    if score is None or type(claimed) is not int or score != claimed:
        return 0, 0, 3
    best = task["best_score"]
    optimum = 8 if score == best else 4 if best > 0 and score * 10 >= best * 9 else 0
    tie = schedule == task["best_schedule"]
    return 8 + optimum + 4 * tie, 1 + bool(optimum) + tie, 3


def _grade_patch(task: dict, answer: Any) -> tuple[float, int, int]:
    if not isinstance(answer, dict) or not isinstance(patches := answer.get("patches"), list) or not 1 <= len(patches) <= 4:
        return 0, 0, 10
    lines = task["lines"].copy()
    edited = set()
    for patch in patches:
        if not isinstance(patch, dict):
            return 0, 0, 10
        line, replacement = patch.get("line"), patch.get("replace")
        if (type(line) is not int or not 1 <= line <= len(lines) or line in edited
                or not isinstance(replacement, str) or not replacement.strip() or len(replacement.splitlines()) != 1
                or any(char in replacement for char in ("\r", "\n", ";"))):
            return 0, 0, 10
        original = lines[line - 1]
        indent = original[:len(original) - len(original.lstrip())]
        lines[line - 1] = replacement if replacement[:1].isspace() else indent + replacement
        edited.add(line)
    passed = _run_python_tests("\n".join(lines), task)
    if passed is None:
        return 0, 0, 10
    reported = answer.get("bug_lines")
    hits = set()
    if isinstance(reported, list) and len(reported) <= 3:
        hits = {line for line in reported if type(line) is int} & set(task["bug_lines"])
    return round(1.6 * passed + 2 * len(hits), 2), passed, 10


def _exact_match(value: Any, expected: Any) -> bool:
    if type(value) is not type(expected):
        return False
    if isinstance(expected, list):
        return len(expected) == len(value) and all(_exact_match(a, b) for a, b in zip(value, expected))
    return value == expected


def _grade_state(task: dict, answer: Any) -> tuple[float, int, int]:
    expected = task["expected"]
    passed = (sum(key in answer and _exact_match(answer[key], value) for key, value in expected.items())
              if isinstance(answer, dict) else 0)
    return 2 * passed, passed, 10


def _grade_rules(task: dict, answer: Any, clean: bool) -> tuple[float, int, int]:
    if not isinstance(answer, dict):
        return 0, 0, 10
    body_key, rank, expected = task["body"], task["rank"], task["expected"]
    body = answer.get(body_key)
    valid_body = isinstance(body, dict)
    values, want = body if valid_body else {}, expected[body_key]
    checks = (
        clean, valid_body and "mode" in answer,
        type(values.get(rank)) is int and type(values.get("sum")) is int and isinstance(values.get("tag"), str)
        and isinstance(values.get("ids"), list) and all(type(item) is int for item in values["ids"]),
        _exact_match(values.get(rank), want[rank]), valid_body and task["omit"] not in values,
        _exact_match(values.get("ids"), want["ids"]), _exact_match(values.get("sum"), want["sum"]),
        _exact_match(values.get("tag"), want["tag"]), answer.get("mode") == expected["mode"],
        set(answer) == set(expected) and set(values) == set(want),
    )
    passed = sum(checks)
    return 2 * passed, passed, 10


def _unique_object(items: list[tuple[str, Any]]) -> dict:
    output = dict(items)
    if len(output) != len(items):
        raise ValueError("Duplicate JSON key")
    return output


def _invalid_constant(_: str) -> None:
    raise ValueError("Expected finite JSON values")


def grade_canary_response(bundle: dict, raw_text: str) -> dict[str, Any]:
    text = raw_text.strip()
    clean = raw_text.startswith("{") and raw_text.endswith("}") and chr(96) * 3 not in raw_text
    fence = chr(96) * 3
    if text.startswith(fence) and text.endswith(fence):
        text = text.partition("\n")[2][:-3].strip()
    parsed = None
    if estimate_tokens(text) <= MAX_RESPONSE_PARSE_TOKENS:
        try:
            parsed = json.loads(text, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
        except (ValueError, RecursionError):
            parsed = None
    answers = parsed if isinstance(parsed, dict) else {}
    task = bundle["tasks"]
    solution = answers.get("t1")
    interval = (_run_python_tests(solution, task["t1"]) or 0) if isinstance(solution, str) else 0
    grades = (
        (2 * interval, interval, 10), _grade_schedule(task["t2"], answers.get("t2")),
        _grade_patch(task["t3"], answers.get("t3")), _grade_state(task["t4"], answers.get("t4")),
        _grade_rules(task["t5"], answers.get("t5"), clean),
    )
    tasks = [{"id": ident, "label": label, "score": score, "max_score": cap, "passed": score == cap,
              "passed_cases": passed, "total_cases": total}
             for (ident, label, cap), (score, passed, total) in zip(TASK_META, grades)]
    return {"parse_ok": isinstance(parsed, dict), "total_score": round(sum(t["score"] for t in tasks), 2),
            "tasks": tasks}


def project_task_scores(rows: Any) -> list[dict]:
    if not isinstance(rows, list):
        return []
    index = {row["id"]: row for row in rows if isinstance(row, dict) and isinstance(row.get("id"), str)}
    tasks = []
    for ident, label, cap in TASK_META:
        if (row := index.get(ident)) is None:
            continue
        score = round(min(cap, max(0.0, number(row.get("score")) or 0.0)), 2)
        total = 3 if ident == "t2" else 10
        passed = row.get("passed_cases")
        tasks.append({"id": ident, "label": label, "score": score, "max_score": cap, "passed": score == cap,
                      "passed_cases": min(total, max(0, passed)) if type(passed) is int else 0, "total_cases": total})
    return tasks


def group_model(provider: str, model: str) -> str:
    clean = model_id(model, "")
    if provider == "antigravity":
        for effort in ("tiered-xhigh", "tiered-medium", "tiered-high", "tiered-low", *CANARY_EFFORTS, "max", "default"):
            if clean.endswith("-" + effort):
                return clean[:-(len(effort) + 1)]
    return clean


def cooldown_remaining(ts: str | None, now: datetime, cooldown_sec: int) -> int:
    at = as_utc(ts)
    return max(0, math.ceil(cooldown_sec - (now - at).total_seconds())) if at else 0


def _components_by_day(rows: list[dict]) -> list[list[float]]:
    days = defaultdict(list)
    for row in rows:
        days[as_utc(row["ts"]).date()].append(row["total_score"])
    return [days[day] for day in sorted(days)]


def _bootstrap_upper_975(baseline_runs: list[dict], recent_runs: list[dict]) -> float:
    earlier, latest = _components_by_day(baseline_runs), _components_by_day(recent_runs)
    rng = random.Random(20261202)
    differences = []
    for _ in range(1000):
        earlier_mean = mean(score for block in rng.choices(earlier, k=len(earlier)) for score in block)
        latest_mean = mean(score for block in rng.choices(latest, k=len(latest)) for score in block)
        differences.append(latest_mean - earlier_mean)
    return sorted(differences)[int(0.975 * 999)]


def _median_shift(baseline: list[dict], recent: list[dict], field: str) -> float | None:
    old = [value for row in baseline if (value := number(row.get(field))) is not None]
    new = [value for row in recent if (value := number(row.get(field))) is not None]
    anchor = median(old) if old else 0
    return (median(new) - anchor) / anchor * 100 if anchor > 0 and new else None


def evaluate_canary_history(
    runs: list[dict], provider: str, *, active_model: str = "", active_effort: str = "",
    now_utc: datetime | None = None, cooldown_sec: int = DEFAULT_COOLDOWN_SEC, cli_available: bool = True,
) -> dict[str, Any]:
    now = now_utc or datetime.now(timezone.utc)
    timed = [(at, row) for row in runs if row.get("provider") == provider and (at := as_utc(row.get("ts"))) and at <= now]
    rows = [row for _, row in sorted(timed, key=lambda pair: pair[0])]

    def group(row: dict) -> tuple[str, str]:
        return group_model(provider, row.get("model", "")), effort_id(row.get("effort")).removeprefix("tiered-")

    valid = [row for row in rows if not row.get("excluded") and number(row.get("total_score")) is not None]
    valid_exams = [row for row in valid if row.get("run_kind", "canary") == "canary"]
    active = group({"model": active_model, "effort": active_effort})
    fallback = valid_exams or valid or rows
    selected = active if active[0] and any(group(row) == active for row in valid_exams) else (
        group(fallback[-1]) if fallback else active
    )
    comparable = [row for row in valid_exams if group(row) == selected]
    recent_group = [row for row in rows if group(row) == selected and as_utc(row["ts"]) >= now - timedelta(days=30)]
    excluded_ratio = sum(bool(row.get("excluded")) for row in recent_group) / len(recent_group) if recent_group else 0.0
    quality = len(recent_group) >= 3 and excluded_ratio > 0.20
    tiers = defaultdict(list)
    for row in valid:
        model, effort = group(row)
        if row.get("run_kind") == "calibration" and model == selected[0] and effort in _TIER_LABELS:
            tiers[effort].append(row["total_score"])
    anchors = {effort: round(mean(scores), 2) for effort, scores in tiers.items()}

    count = len(comparable)
    if count >= 6:
        split = count - 4 if count >= 8 else max(3, count - 2)
        baseline, recent = comparable[:split], comparable[split:]
    else:
        baseline, recent = comparable[:-1], comparable[-1:]
    anchor = mean(row["total_score"] for row in baseline) if baseline else None
    current = mean(row["total_score"] for row in recent) if recent else None
    baseline_ready = count >= 6 and bool(anchor)
    delta = (current - anchor) / anchor * 100 if anchor and current is not None else None
    reasoning = _median_shift(baseline, recent, "reasoning_tokens")
    latency = _median_shift(baseline, recent, "latency_ms")
    tier = None
    if current is not None and len(anchors) >= 2:
        effort = min(anchors, key=lambda e: (abs(anchors[e] - current), _TIER_LABELS[e]))
        tier = f"约等效 {_TIER_LABELS[effort]} 档"
    latest = recent[-1] if recent else None
    upper = None
    batches = []
    if baseline_ready and delta is not None and delta <= -15.0 and len(recent) >= 4:
        midpoint = len(recent) // 2
        batches = [(mean(row["total_score"] for row in batch) - anchor) / anchor * 100
                   for batch in (recent[:midpoint], recent[midpoint:])]
        upper = _bootstrap_upper_975(baseline, recent)

    if latest is None:
        status, tone, headline = (
            "untested", "info", f"尚未盲考 · 可手动考它 5 题（单次熔断上限 ${DEFAULT_BUDGET_USD:.2f}）",
        )
    else:
        if quality and sum(not row.get("excluded") for row in recent_group) < 2:
            status, tone, message = "sample_quality_insufficient", "warn", "有效样本不足"
        elif upper is not None and upper < 0 and all(drop <= -15.0 for drop in batches):
            status, tone, message = "confirmed_degraded", "bad", "两批实测确认下降"
        elif quality or (delta is not None and delta <= -8.0) or (not baseline_ready and latest["total_score"] < 75):
            status, tone, message = "watch", "warn", "建议冷却后复测"
        elif delta is not None and delta > -8.0 and (baseline_ready or latest["total_score"] >= 80):
            status, tone, message = "healthy", "good", "满血稳定" if baseline_ready else "初步稳定"
        else:
            status, tone, message = "collecting", "info", "正在积累同档位基线"
        headline = f"当前 {current:g}/100"
        if delta is not None:
            headline += f"，较满血基线 {delta:+.0f}%"
        if tier:
            headline += f"，{tier}"
        headline += f" · {message}"

    charged = next((row for row in reversed(rows) if row.get("status") not in BLOCKED_STATUSES), None)
    charged_at = as_utc(charged["ts"]) if charged else None
    cooldown_until = charged_at + timedelta(seconds=cooldown_sec) if charged_at else None
    expert = f"盲考基线 {len(baseline)} 次，比较样本 {len(recent)} 次，近 30 天排除比例 {excluded_ratio:.0%}"
    if upper is not None:
        expert += f"，按天重采样差值上界 {upper:.2f} 分"
    if reasoning is not None:
        expert += f"，思考量 {reasoning:+.0f}%"
    if latency is not None:
        expert += f"，延迟 {latency:+.0f}%"
    return {
        "status": status, "tone": tone, "headline": headline, "expert_summary": expert,
        "model": selected[0], "effort": selected[1],
        "baseline_score": anchor, "baseline_ready": baseline_ready, "recent_mean_score": current,
        "latest_score": latest["total_score"] if latest else None, "api_usd": number(latest.get("api_usd")) if latest else None,
        "tasks": project_task_scores(latest.get("tasks")) if latest else [],
        "latest_status": rows[-1].get("status", "") if rows and rows[-1].get("status") in RUN_STATUSES else "",
        "retention_pct": current / anchor * 100 if anchor and current is not None else None, "degrade_pct": delta,
        "reasoning_shift_pct": reasoning, "latency_shift_pct": latency,
        "reasoning_drop_30pct": reasoning is not None and reasoning <= -30.0,
        "latency_spike_30pct": latency is not None and latency >= 30.0,
        "tier_anchors": anchors, "equivalent_tier": tier, "bootstrap_upper_975": upper, "batch_degrade_pct": batches,
        "excluded_ratio": excluded_ratio, "sample_quality_insufficient": quality,
        "cli_available": cli_available, "cli_hint": CLI_HINTS.get(provider, "") if not cli_available else "",
        "cooldown_until_iso": iso_utc(cooldown_until) if cooldown_until else None,
        "cooldown_remaining_sec": cooldown_remaining(charged["ts"] if charged else None, now, cooldown_sec),
    }
