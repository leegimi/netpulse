"""Async SQLite storage layer with WAL mode for NetPulse historical telemetry."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import statistics
import tempfile
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import aiosqlite

from .cognition import ROLES, TURN_COUNTS, TURN_FLAGS, TURN_IDS, TURN_TIMINGS
from .cognition.canary import (
    BLOCKED_STATUSES, ERROR_CODES, PROVIDERS, RUN_KINDS, RUN_STATUSES, SUITE_VERSION,
    cooldown_remaining, project_task_scores,
)
from .cognition.passive import sanitize_baseline
from .cognition.runners import canary_usage_event
from .config import MonitorConfig, detect_windows_system_proxy
from .telemetry import as_utc, effort_id, iso_utc, model_id, number, token_count
from .telemetry.tail import make_event_key

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
DEFAULT_DB_PATH = DATA_DIR / "netpulse.db"

_USAGE_FIELDS = {
    "base_model": "", "effort": "", "uncached_input": 0, "cached_input": 0,
    "output_tokens": 0, "reasoning_tokens": 0, "api_usd": 0.0, "codex_credits": 0.0,
    "cache_saved_usd": 0.0, "thinking_chars": 0, "has_thinking": False,
    "is_cold_rebill": False, "is_billable": True,
}
_OBSERVATION_FIELDS = {"resets_at": None, "plan_type": "", "rate_limit_reached_type": ""}
_CURSOR_FIELDS = frozenset({
    "file_id", "file_generation", "byte_offset", "file_size", "mtime_ns", "checkpoint",
    "meta_source", "cur_model", "cur_effort", "segment_index", "pending_segment_reset", "latest_rl_ts",
    "prev_tot_input", "prev_tot_cached", "prev_tot_out", "prev_tot_rea", "prev_tot_written",
    "markers", "saw_invoke_subagent", "referenced_subagents", "errors",
})
_TURN_CHECKPOINT_NUMBERS = (
    "offset", "context_tokens", "context_window", "prev_tot_input", "prev_tot_cached",
    "prev_tot_out", "prev_tot_rea", "prev_tot_written",
)
_HASH = re.compile(r"[0-9a-f]{64}")
_CANARY_COUNTS = ("uncached_input", "cached_input", "output_tokens", "reasoning_tokens")
_CANARY_FIELDS = (
    "run_id", "batch_id", "ts", "provider", "run_kind", "suite_version", "run_seq", "instance_id",
    "model", "base_model", "effort", "status", "excluded", "budget_exceeded", "total_score", "task_scores_json",
    *_CANARY_COUNTS, "api_usd", "codex_credits", "latency_ms", "error_code",
)


class CanaryBusyError(Exception):
    """A requested provider already has a reserved run."""


class CanaryCooldownError(Exception):
    def __init__(self, retry_after_sec: int) -> None:
        super().__init__("Canary cooldown")
        self.retry_after_sec = retry_after_sec


def _hashed_id(namespace: str, value: Any) -> str:
    if not isinstance(value, str) or not value:
        return ""
    return value if _HASH.fullmatch(value) else make_event_key(namespace, json.dumps(value, ensure_ascii=True))


def _canary_projection(row: dict[str, Any]) -> dict[str, Any]:
    provider, kind, status = row.get("provider"), row.get("run_kind", "canary"), row.get("status")
    run_id, batch_id = _hashed_id("canary_run", row.get("run_id")), _hashed_id("canary_batch", row.get("batch_id"))
    stamp = as_utc(row.get("ts"))
    if provider not in PROVIDERS or kind not in RUN_KINDS or not run_id or not batch_id or stamp is None:
        raise ValueError("Invalid canary record")
    status = status if isinstance(status, str) and status in RUN_STATUSES else "internal_error"
    error = row.get("error_code")
    error = error if isinstance(error, str) and error in ERROR_CODES else status if status != "completed" else ""
    version = row.get("suite_version")
    version = version if isinstance(version, str) and re.fullmatch(r"np-canary-v\d{1,3}\.\d{1,3}", version) else SUITE_VERSION
    instance = row.get("instance_id")
    instance = instance if isinstance(instance, str) and re.fullmatch(r"[0-9a-f]{16}", instance) else ""
    latency = number(row.get("latency_ms"))
    return {
        "run_id": run_id, "batch_id": batch_id, "ts": iso_utc(stamp), "provider": provider, "run_kind": kind,
        "suite_version": version, "run_seq": token_count(row.get("run_seq")), "instance_id": instance,
        "model": model_id(row.get("model")), "base_model": model_id(row.get("base_model")),
        "effort": effort_id(row.get("effort")), "status": status,
        "excluded": status != "completed" or row.get("excluded") in (True, 1),
        "budget_exceeded": status == "budget_exceeded" or row.get("budget_exceeded") in (True, 1), "error_code": error,
        "total_score": round(min(100.0, max(0.0, number(row.get("total_score")) or 0.0)), 2),
        "tasks": project_task_scores(row.get("tasks")),
        "latency_ms": latency if latency is not None and latency >= 0 else None,
        **{key: token_count(row.get(key)) for key in _CANARY_COUNTS},
        **{key: max(0.0, number(row.get(key)) or 0.0) for key in ("api_usd", "codex_credits")},
    }


def _private_canary_key(path: Path) -> str:
    try:
        secret = path.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        secret = secrets.token_hex(32)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="ascii", dir=path.parent, delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(secret)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    if not _HASH.fullmatch(secret):
        raise ValueError("Invalid local canary key")
    return secret


def _turn_projection(row: dict[str, Any]) -> dict[str, Any] | None:
    provider, role = row.get("provider"), row.get("role")
    start, end = as_utc(row.get("started_at")), as_utc(row.get("ended_at"))
    turn_key = _hashed_id("turn", row.get("turn_key"))
    session = _hashed_id("turn_session", row.get("session_id"))
    if (provider not in ("codex", "antigravity") or not isinstance(role, str) or role not in ROLES
            or start is None or end is None or end < start or not turn_key or not session):
        return None
    return {
        "turn_key": turn_key, "provider": provider, "session_id": session, "role": role,
        "model": model_id(row.get("model")), "base_model": model_id(row.get("base_model")),
        "effort": effort_id(row.get("effort")), "started_at": iso_utc(start), "ended_at": iso_utc(end),
        **{key: token_count(row.get(key)) for key in TURN_COUNTS},
        **{key: row.get(key) is True or (type(row.get(key)) is int and row[key] == 1) for key in TURN_FLAGS},
        **{key: value if (value := number(row.get(key))) is not None and value >= 0 else None
           for key in TURN_TIMINGS},
    }


def _cursor_json(state: dict[str, Any]) -> str:
    projected = {key: value for key, value in state.items()
                 if key in _CURSOR_FIELDS and key not in ("file_id", "byte_offset")}
    checkpoint = state.get("turn_checkpoint")
    if isinstance(checkpoint, dict):
        carry = {key: token_count(checkpoint[key]) for key in _TURN_CHECKPOINT_NUMBERS if key in checkpoint}
        if "cur_model" in checkpoint:
            carry["cur_model"] = model_id(checkpoint["cur_model"])
        if "cur_effort" in checkpoint:
            carry["cur_effort"] = effort_id(checkpoint["cur_effort"])
        for key in ("meta_source", "turn_source_role"):
            if isinstance(checkpoint.get(key), str) and checkpoint[key] in ROLES:
                carry[key] = checkpoint[key]
        projected["turn_checkpoint"] = carry
    active = state.get("active_turn")
    if isinstance(active, dict) and (turn := _turn_projection(active)) is not None:
        projected["active_turn"] = turn
    return json.dumps(projected, allow_nan=False)


def _serializable_meta(row: dict[str, Any], fields: tuple[str, ...]) -> str:
    meta = row.get("meta", {})
    return json.dumps({key: meta[key] for key in fields
                       if key in meta and (isinstance(meta[key], bool) or number(meta[key]) is not None)})


def _quota_snapshot_projection(snap: dict[str, Any]) -> dict[str, Any]:
    """Project only calibration numbers and model identifiers, including for legacy rows."""
    projected: dict[str, Any] = {
        "window_type": "weekly" if snap.get("window_type") == "weekly" else "5h",
    }
    for name in ("ts", "window_start_ts", "resets_at"):
        at = as_utc(snap.get(name))
        if at is not None:
            projected[name] = iso_utc(at)
    for name in ("remaining_pct", "used_pct", "minutes_to_reset", "measured_turns", "measured_tokens",
                 "measured_usd", "usd_uncached_in", "usd_cache_read", "usd_output", "cold_rebill_usd",
                 "usd_per_pct", "implied_full_usd"):
        projected[name] = number(snap.get(name))
    tier = snap.get("tier_bucket")
    projected["tier_bucket"] = effort_id(tier) or (tier if tier in ("mixed", "hydrogen/sub", "none") else "none")
    projected["tier_mix_label"] = projected["tier_bucket"]
    confidence = snap.get("confidence")
    projected["confidence"] = confidence if confidence in ("high", "medium", "low") else "low"
    by_model = []
    for row in snap.get("by_model_effort") or []:
        if isinstance(row, dict):
            by_model.append({
                "model": model_id(row.get("model")),
                "base_model": model_id(row.get("base_model")),
                "effort": effort_id(row.get("effort")),
                **{name: number(row.get(name)) for name in ("turns", "uncached_input", "cache_read",
                                                           "output_tokens", "total_tokens", "thinking_pct",
                                                           "api_usd", "share_pct")},
            })
    projected["by_model_effort"] = by_model
    return projected


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    def __init__(self, db_path: Path | str = DEFAULT_DB_PATH) -> None:
        self.db_path = Path(db_path)
        self._conn: aiosqlite.Connection | None = None
        self.dual_snapshot: dict[str, Any] | None = None

    async def init(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(str(self.db_path))
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.execute("PRAGMA synchronous=NORMAL;")
        await self._conn.execute("PRAGMA foreign_keys=ON;")
        await self._create_tables()
        await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database not initialized")
        return self._conn

    async def _create_tables(self) -> None:
        await self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS latency_rounds (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                proxy_avg_ms REAL,
                proxy_jitter_ms REAL,
                proxy_loss_pct REAL,
                direct_avg_ms REAL,
                direct_loss_pct REAL,
                stability_score INTEGER,
                status TEXT NOT NULL,
                exit_ip TEXT,
                cf_colo TEXT,
                details_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_latency_ts ON latency_rounds(ts);

            CREATE TABLE IF NOT EXISTS speed_tests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                trigger TEXT NOT NULL,
                preset TEXT NOT NULL,
                download_mbps REAL,
                upload_mbps REAL,
                unloaded_ms REAL,
                unloaded_jitter_ms REAL,
                loaded_down_ms REAL,
                loaded_up_ms REAL,
                bufferbloat_grade TEXT,
                bytes_used INTEGER DEFAULT 0,
                cf_colo TEXT,
                exit_ip TEXT,
                details_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_speed_ts ON speed_tests(ts);

            CREATE TABLE IF NOT EXISTS ip_reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                trigger TEXT NOT NULL,
                proxy_ipv4 TEXT,
                proxy_ipv6 TEXT,
                direct_ipv4 TEXT,
                country_code TEXT,
                country TEXT,
                city TEXT,
                asn TEXT,
                org TEXT,
                isp TEXT,
                ip_type TEXT,
                is_native INTEGER DEFAULT -1,
                purity_score INTEGER,
                risk_level TEXT,
                dnsbl_listed INTEGER DEFAULT 0,
                dnsbl_checked INTEGER DEFAULT 0,
                details_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_ip_ts ON ip_reports(ts);

            CREATE TABLE IF NOT EXISTS dns_leaks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                trigger TEXT NOT NULL,
                verdict TEXT NOT NULL,
                leaked INTEGER NOT NULL DEFAULT 0,
                proxy_ip TEXT,
                proxy_country TEXT,
                direct_ip TEXT,
                direct_country TEXT,
                proxy_dns_count INTEGER DEFAULT 0,
                system_dns_count INTEGER DEFAULT 0,
                details_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_dns_ts ON dns_leaks(ts);

            CREATE TABLE IF NOT EXISTS unlock_reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                exit_ip TEXT,
                passed_count INTEGER DEFAULT 0,
                total_count INTEGER DEFAULT 0,
                details_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_unlock_ts ON unlock_reports(ts);

            CREATE TABLE IF NOT EXISTS ai_reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                overall_score INTEGER,
                overall_grade TEXT,
                openai_score INTEGER,
                claude_score INTEGER,
                google_score INTEGER,
                details_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_ai_ts ON ai_reports(ts);

            CREATE TABLE IF NOT EXISTS gpt_degrade_checks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                trigger TEXT NOT NULL,
                overall_status TEXT NOT NULL,
                health_score INTEGER,
                exit_ip TEXT,
                cf_colo TEXT,
                pow_difficulty_hex TEXT,
                pow_expected_hashes REAL,
                pow_tier TEXT,
                avg_reasoning_pct REAL,
                weekly_used_pct REAL,
                primary_5h_used_pct REAL,
                details_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_gpt_degrade_ts ON gpt_degrade_checks(ts);

            CREATE TABLE IF NOT EXISTS agy_degrade_checks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                trigger TEXT NOT NULL,
                overall_status TEXT NOT NULL,
                health_score INTEGER,
                google_country TEXT,
                google_captcha INTEGER DEFAULT 0,
                latest_main_model TEXT,
                latest_main_effort TEXT,
                thinking_pct REAL,
                burn_5h_weighted_m REAL,
                cache_hit_5h_pct REAL,
                cold_rebills_5h INTEGER DEFAULT 0,
                details_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_agy_degrade_ts ON agy_degrade_checks(ts);

            CREATE TABLE IF NOT EXISTS agy_quota_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                window_type TEXT NOT NULL,
                remaining_pct REAL NOT NULL,
                used_pct REAL NOT NULL,
                minutes_to_reset REAL,
                window_start_ts TEXT NOT NULL,
                measured_turns INTEGER DEFAULT 0,
                measured_tokens INTEGER DEFAULT 0,
                measured_usd REAL DEFAULT 0,
                usd_per_pct REAL,
                implied_full_usd REAL,
                note TEXT DEFAULT '',
                details_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_agy_quota_ts ON agy_quota_snapshots(ts);

            CREATE TABLE IF NOT EXISTS telemetry_cursors (
                source TEXT NOT NULL,
                file_key TEXT NOT NULL,
                file_id TEXT NOT NULL DEFAULT '',
                byte_offset INTEGER NOT NULL DEFAULT 0,
                state_json TEXT NOT NULL DEFAULT '{}',
                updated_at TEXT NOT NULL,
                PRIMARY KEY (source, file_key)
            );

            CREATE TABLE IF NOT EXISTS usage_events (
                event_key TEXT NOT NULL UNIQUE,
                provider TEXT NOT NULL,
                ts TEXT NOT NULL,
                session_id TEXT NOT NULL,
                role TEXT NOT NULL,
                model TEXT NOT NULL,
                base_model TEXT NOT NULL DEFAULT '',
                effort TEXT NOT NULL DEFAULT '',
                uncached_input INTEGER NOT NULL DEFAULT 0,
                cached_input INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                reasoning_tokens INTEGER NOT NULL DEFAULT 0,
                api_usd REAL NOT NULL DEFAULT 0.0,
                codex_credits REAL NOT NULL DEFAULT 0.0,
                cache_saved_usd REAL NOT NULL DEFAULT 0.0,
                thinking_chars INTEGER NOT NULL DEFAULT 0,
                has_thinking INTEGER NOT NULL DEFAULT 0,
                is_cold_rebill INTEGER NOT NULL DEFAULT 0,
                is_billable INTEGER NOT NULL DEFAULT 1,
                meta_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE INDEX IF NOT EXISTS idx_usage_provider_ts ON usage_events(provider, ts);
            CREATE INDEX IF NOT EXISTS idx_usage_ts ON usage_events(ts);
            CREATE INDEX IF NOT EXISTS idx_usage_session_role ON usage_events(provider, session_id, role);

            CREATE TABLE IF NOT EXISTS quota_observations (
                idempotency_key TEXT NOT NULL UNIQUE,
                provider TEXT NOT NULL,
                window_type TEXT NOT NULL,
                limit_id TEXT NOT NULL DEFAULT 'default',
                window_minutes INTEGER NOT NULL DEFAULT 300,
                observed_at TEXT NOT NULL,
                resets_at TEXT,
                used_pct REAL NOT NULL,
                remaining_pct REAL NOT NULL,
                source TEXT NOT NULL,
                plan_type TEXT DEFAULT '',
                rate_limit_reached_type TEXT DEFAULT '',
                meta_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE INDEX IF NOT EXISTS idx_qobs_provider_win ON quota_observations(provider, window_type, observed_at);

            CREATE TABLE IF NOT EXISTS turn_telemetry (
                turn_key TEXT NOT NULL UNIQUE,
                provider TEXT NOT NULL,
                session_id TEXT NOT NULL,
                role TEXT NOT NULL,
                model TEXT NOT NULL,
                base_model TEXT NOT NULL,
                effort TEXT NOT NULL,
                started_at TEXT NOT NULL,
                ended_at TEXT NOT NULL,
                context_tokens INTEGER NOT NULL DEFAULT 0,
                tool_calls_total INTEGER NOT NULL DEFAULT 0,
                tool_calls_decidable INTEGER NOT NULL DEFAULT 0,
                tool_calls_failed INTEGER NOT NULL DEFAULT 0,
                tool_calls_unknown INTEGER NOT NULL DEFAULT 0,
                tool_retries INTEGER NOT NULL DEFAULT 0,
                edit_calls_total INTEGER NOT NULL DEFAULT 0,
                edit_repeat_3plus INTEGER NOT NULL DEFAULT 0,
                edit_rewrite_after_fail INTEGER NOT NULL DEFAULT 0,
                reasoning_tokens INTEGER NOT NULL DEFAULT 0,
                billable_output_tokens INTEGER NOT NULL DEFAULT 0,
                thinking_chars INTEGER NOT NULL DEFAULT 0,
                visible_chars INTEGER NOT NULL DEFAULT 0,
                thinking_observable INTEGER NOT NULL DEFAULT 0,
                success_tool_steps INTEGER NOT NULL DEFAULT 0,
                user_aborted INTEGER NOT NULL DEFAULT 0,
                abnormal_aborted INTEGER NOT NULL DEFAULT 0,
                premature_compacted INTEGER NOT NULL DEFAULT 0,
                excluded_perm_denied INTEGER NOT NULL DEFAULT 0,
                excluded_rate_limited INTEGER NOT NULL DEFAULT 0,
                excluded_tool_unavailable INTEGER NOT NULL DEFAULT 0,
                ttft_ms REAL,
                duration_ms REAL,
                long_stall_count INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_turn_provider_end ON turn_telemetry(provider, ended_at);

            CREATE TABLE IF NOT EXISTS cognition_baselines (
                group_key TEXT PRIMARY KEY,
                provider TEXT NOT NULL,
                model TEXT NOT NULL,
                effort TEXT NOT NULL,
                frozen INTEGER NOT NULL DEFAULT 0,
                frozen_at TEXT,
                baseline_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS canary_runs (
                run_id TEXT NOT NULL UNIQUE,
                batch_id TEXT NOT NULL,
                ts TEXT NOT NULL,
                provider TEXT NOT NULL,
                run_kind TEXT NOT NULL DEFAULT 'canary',
                suite_version TEXT NOT NULL,
                run_seq INTEGER NOT NULL,
                instance_id TEXT NOT NULL,
                model TEXT NOT NULL,
                base_model TEXT NOT NULL DEFAULT '',
                effort TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL,
                excluded INTEGER NOT NULL DEFAULT 0,
                budget_exceeded INTEGER NOT NULL DEFAULT 0,
                total_score REAL NOT NULL DEFAULT 0.0,
                task_scores_json TEXT NOT NULL DEFAULT '[]',
                uncached_input INTEGER NOT NULL DEFAULT 0,
                cached_input INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                reasoning_tokens INTEGER NOT NULL DEFAULT 0,
                api_usd REAL NOT NULL DEFAULT 0.0,
                codex_credits REAL NOT NULL DEFAULT 0.0,
                latency_ms REAL,
                error_code TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_canary_provider_ts ON canary_runs(provider, ts);

            CREATE TABLE IF NOT EXISTS canary_reservations (
                provider TEXT PRIMARY KEY,
                batch_id TEXT NOT NULL,
                started_at TEXT NOT NULL,
                lease_until TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                severity TEXT NOT NULL,
                category TEXT NOT NULL,
                title TEXT NOT NULL,
                message TEXT NOT NULL,
                meta_json TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
            """
        )
        async with self.conn.execute("PRAGMA table_info('agy_quota_snapshots')") as cursor:
            columns = {row["name"] for row in await cursor.fetchall()}
        if "idempotency_key" not in columns:
            await self.conn.execute("ALTER TABLE agy_quota_snapshots ADD COLUMN idempotency_key TEXT")
        await self.conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_agy_quota_idem "
            "ON agy_quota_snapshots(idempotency_key) WHERE idempotency_key IS NOT NULL"
        )

    async def get_telemetry_cursors(self, source: str) -> dict[str, dict[str, Any]]:
        async with self.conn.execute(
            "SELECT file_key, file_id, byte_offset, state_json FROM telemetry_cursors WHERE source = ?", (source,)
        ) as cursor:
            rows = await cursor.fetchall()
        return {row["file_key"]: {**json.loads(row["state_json"]), "file_id": row["file_id"],
                                  "byte_offset": row["byte_offset"]} for row in rows}

    async def get_dual_monitor_revision(self) -> int:
        return await self._read_dual_revision(self.conn)

    @staticmethod
    async def _read_dual_revision(conn: aiosqlite.Connection) -> int:
        async with conn.execute("SELECT value FROM settings WHERE key = 'dual_monitor_revision'") as cursor:
            row = await cursor.fetchone()
        return int(row[0]) if row else 0

    @staticmethod
    async def _increment_dual_revision(conn: aiosqlite.Connection) -> int:
        async with conn.execute(
            """
            INSERT INTO settings(key, value, updated_at) VALUES ('dual_monitor_revision', '1', ?)
            ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1, updated_at = excluded.updated_at
            RETURNING value
            """,
            (utc_now_iso(),),
        ) as cursor:
            row = await cursor.fetchone()
        return int(row[0])

    async def bump_dual_monitor_revision(self, commit: bool = True) -> int:
        if not commit:
            return await self._increment_dual_revision(self.conn)
        async with aiosqlite.connect(self.db_path) as conn:
            revision = await self._increment_dual_revision(conn)
            await conn.commit()
        return revision

    async def bump_dual_monitor_revision_if_current(self, expected: int) -> int | None:
        async with aiosqlite.connect(self.db_path) as conn:
            await conn.execute("BEGIN IMMEDIATE")
            if await self._read_dual_revision(conn) != expected:
                return None
            revision = await self._increment_dual_revision(conn)
            await conn.commit()
            return revision

    async def write_dual_snapshot_if_current(self, revision: int, write: Callable[[], None]) -> bool:
        # The API and stdio bridge can share the database and the export path.
        async with aiosqlite.connect(self.db_path) as conn:
            await conn.execute("BEGIN IMMEDIATE")
            if await self._read_dual_revision(conn) != revision:
                return False
            await asyncio.to_thread(write)
            await conn.commit()
            return True

    @staticmethod
    async def _insert_usage_events(conn: aiosqlite.Connection, rows: list[dict[str, Any]]) -> bool:
        fields = ("event_key", "provider", "ts", "session_id", "role", "model", *_USAGE_FIELDS)
        params = [
            tuple(row.get(field, _USAGE_FIELDS.get(field)) for field in fields)
            + (_serializable_meta(row, ("cache_write_input_tokens", "pricing_known", "long_context_applied")),)
            for row in rows
        ]
        async with conn.executemany(
            f"INSERT OR IGNORE INTO usage_events({','.join(fields)},meta_json) "
            f"VALUES ({','.join('?' for _ in range(len(fields) + 1))})", params,
        ) as cursor:
            return cursor.rowcount > 0

    async def commit_telemetry_batch(
        self,
        source_cursors: list[tuple[str, str, dict[str, Any]]],
        usage_events: list[dict[str, Any]],
        quota_observations: list[dict[str, Any]],
        *,
        agy_subagents: list[str] | None = None,
        turn_records: list[dict[str, Any]] | None = None,
    ) -> tuple[int, bool]:
        # A separate connection keeps unrelated probe writes out of this transaction.
        async with aiosqlite.connect(self.db_path) as conn:
            await conn.execute("BEGIN IMMEDIATE")
            try:
                updated_at = utc_now_iso()
                await conn.executemany(
                    """
                    INSERT INTO telemetry_cursors(source, file_key, file_id, byte_offset, state_json, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(source, file_key) DO UPDATE SET file_id=excluded.file_id, byte_offset=excluded.byte_offset,
                    state_json=excluded.state_json, updated_at=excluded.updated_at
                    """,
                    [(source, key, state.get("file_id", ""), state.get("byte_offset", 0),
                      _cursor_json(state), updated_at) for source, key, state in source_cursors],
                )
                changed = False
                if usage_events:
                    changed = await self._insert_usage_events(conn, usage_events)
                if quota_observations:
                    fields = ("idempotency_key", "provider", "window_type", "limit_id", "window_minutes",
                              "observed_at", "used_pct", "remaining_pct", "source", *_OBSERVATION_FIELDS)
                    params = [
                        tuple(row.get(field, _OBSERVATION_FIELDS.get(field)) for field in fields)
                        + (_serializable_meta(row, ("has_credits", "unlimited", "credit_balance")),)
                        for row in quota_observations
                    ]
                    async with conn.executemany(
                        f"INSERT OR IGNORE INTO quota_observations({','.join(fields)},meta_json) "
                        f"VALUES ({','.join('?' for _ in range(len(fields) + 1))})",
                        params,
                    ) as cursor:
                        changed = cursor.rowcount > 0 or changed
                if turn_records:
                    fields = (*TURN_IDS, *TURN_COUNTS, *TURN_FLAGS, *TURN_TIMINGS)
                    params = [tuple(turn[field] for field in fields) for row in turn_records
                              if (turn := _turn_projection(row)) is not None]
                    async with conn.executemany(
                        f"INSERT OR IGNORE INTO turn_telemetry({','.join(fields)}) "
                        f"VALUES ({','.join('?' for _ in fields)})",
                        params,
                    ) as cursor:
                        changed = cursor.rowcount > 0 or changed
                if agy_subagents:
                    params = [(key,) for key in agy_subagents]
                    for table in ("usage_events", "turn_telemetry"):
                        async with conn.executemany(
                            f"UPDATE {table} SET role = 'subagent' "
                            "WHERE provider = 'antigravity' AND session_id = ? AND role = 'main_chat'",
                            params,
                        ) as cursor:
                            changed = cursor.rowcount > 0 or changed
                revision = await self._read_dual_revision(conn)
                changed = changed or revision == 0
                if changed:
                    revision = await self._increment_dual_revision(conn)
                await conn.commit()
            except BaseException:
                await conn.rollback()
                raise
        return revision, changed

    async def get_usage_events(self, provider: str | None = None, since_iso: str | None = None) -> list[dict[str, Any]]:
        conditions, args = [], []
        if provider is not None:
            conditions.append("provider = ?")
            args.append(provider)
        if since_iso is not None:
            since = as_utc(since_iso)
            conditions.append("ts >= ?")
            args.append(iso_utc(since) if since else since_iso)
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        return await self._get_telemetry_rows(f"SELECT * FROM usage_events{where} ORDER BY ts, rowid", args)

    async def get_quota_observations(
        self, provider: str | None = None, limit: int | None = 200, *, window_type: str | None = None
    ) -> list[dict[str, Any]]:
        conditions, args = [], []
        if provider is not None:
            conditions.append("provider = ?")
            args.append(provider)
        if window_type is not None:
            conditions.append("window_type = ?")
            args.append(window_type)
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        return await self._get_telemetry_rows(
            f"SELECT * FROM quota_observations{where} ORDER BY observed_at DESC, rowid DESC LIMIT ?",
            [*args, limit if limit is not None else -1],
        )

    async def get_turn_telemetry(self, provider: str | None = None, since_iso: str | None = None) -> list[dict[str, Any]]:
        conditions, args = [], []
        if provider is not None:
            conditions.append("provider = ?")
            args.append(provider)
        if since_iso is not None:
            since = as_utc(since_iso)
            conditions.append("ended_at >= ?")
            args.append(iso_utc(since) if since else since_iso)
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        async with self.conn.execute(f"SELECT * FROM turn_telemetry{where} ORDER BY ended_at, rowid", args) as cursor:
            return [{**dict(row), **{key: bool(row[key]) for key in TURN_FLAGS}} for row in await cursor.fetchall()]

    async def get_cognition_baseline(self, group_key: str) -> dict[str, Any] | None:
        async with self.conn.execute("SELECT * FROM cognition_baselines WHERE group_key = ?",
                                     (_hashed_id("cognition", group_key),)) as cursor:
            row = await cursor.fetchone()
        return {**dict(row), "frozen": bool(row["frozen"]),
                "baseline_json": json.loads(row["baseline_json"])} if row else None

    async def save_cognition_baseline(
        self, group_key: str, provider: str, model: str, effort: str, frozen: bool, baseline_json: dict,
    ) -> None:
        key = _hashed_id("cognition", group_key)
        if provider not in ("codex", "antigravity") or not key:
            raise ValueError("Invalid cognition baseline group")
        now = utc_now_iso()
        async with aiosqlite.connect(self.db_path) as conn:
            await conn.execute(
                """
                INSERT INTO cognition_baselines(group_key, provider, model, effort, frozen, frozen_at,
                                                baseline_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(group_key) DO UPDATE SET
                    frozen=excluded.frozen,
                    frozen_at=CASE WHEN excluded.frozen THEN
                        COALESCE(cognition_baselines.frozen_at, excluded.frozen_at) END,
                    baseline_json=excluded.baseline_json, updated_at=excluded.updated_at
                """,
                (key, provider, model_id(model), effort_id(effort), frozen, now if frozen else None,
                 json.dumps(sanitize_baseline(baseline_json), allow_nan=False), now),
            )
            await conn.commit()

    async def get_or_create_canary_secret(self) -> str:
        """Keep key material in an owner-created sidecar, with its fingerprint in settings."""
        path = self.db_path.resolve()
        keyfile = path.with_name(path.name + ".canary-key")
        async with aiosqlite.connect(self.db_path) as conn:
            # Serialize first-use key creation across the API and stdio bridge.
            await conn.execute("BEGIN IMMEDIATE")
            secret = await asyncio.to_thread(_private_canary_key, keyfile)
            fingerprint = hashlib.sha256(bytes.fromhex(secret)).hexdigest()
            await conn.execute(
                """
                INSERT INTO settings(key, value, updated_at) VALUES ('canary_hmac_secret', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                    WHERE settings.value != excluded.value
                """,
                (fingerprint, utc_now_iso()),
            )
            await conn.commit()
        return secret

    async def next_canary_seq(self) -> int:
        async with aiosqlite.connect(self.db_path) as conn:
            async with conn.execute(
                """
                INSERT INTO settings(key, value, updated_at) VALUES ('canary_run_seq', '1', ?)
                ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1, updated_at = excluded.updated_at
                RETURNING value
                """,
                (utc_now_iso(),),
            ) as cursor:
                row = await cursor.fetchone()
            await conn.commit()
            return int(row[0])

    async def save_canary_run(
        self, run_record: dict[str, Any], usage_event: dict[str, Any] | None = None,
    ) -> tuple[int, bool]:
        record = _canary_projection(run_record)
        record["task_scores_json"] = json.dumps(record["tasks"], ensure_ascii=False, allow_nan=False)
        async with aiosqlite.connect(self.db_path) as conn:
            await conn.execute("BEGIN IMMEDIATE")
            try:
                async with conn.execute(
                    f"INSERT OR IGNORE INTO canary_runs({','.join(_CANARY_FIELDS)}) "
                    f"VALUES ({','.join('?' for _ in _CANARY_FIELDS)})",
                    tuple(record[field] for field in _CANARY_FIELDS),
                ) as cursor:
                    changed = cursor.rowcount > 0
                if changed and usage_event is not None and (event := canary_usage_event(record)) is not None:
                    await self._insert_usage_events(conn, [event])
                revision = await self._increment_dual_revision(conn) if changed else await self._read_dual_revision(conn)
                await conn.commit()
            except BaseException:
                await conn.rollback()
                raise
        return revision, changed

    async def get_canary_runs(self, provider: str | None = None, limit: int = 120) -> list[dict[str, Any]]:
        """Return the newest runs first, with parsed, allowlisted task results."""
        where, args = ("WHERE provider = ?", [provider]) if provider is not None else ("", [])
        async with self.conn.execute(
            f"SELECT * FROM canary_runs {where} ORDER BY ts DESC, rowid DESC LIMIT ?",
            (*args, max(0, int(limit))),
        ) as cursor:
            rows = [dict(row) for row in await cursor.fetchall()]
        return [_canary_projection({**row, "tasks": json.loads(row["task_scores_json"])}) for row in rows]

    @staticmethod
    async def _latest_attempt(conn: aiosqlite.Connection, provider: str) -> str | None:
        async with conn.execute(
            "SELECT ts FROM canary_runs WHERE provider = ? AND status NOT IN (?, ?) ORDER BY ts DESC LIMIT 1",
            (provider, *BLOCKED_STATUSES),
        ) as cursor:
            row = await cursor.fetchone()
        return row[0] if row else None

    async def get_latest_canary_ts(self, provider: str) -> str | None:
        return await self._latest_attempt(self.conn, provider)

    async def get_canary_reservations(self) -> dict[str, tuple[str, str]]:
        async with self.conn.execute("SELECT provider, started_at, lease_until FROM canary_reservations") as cursor:
            return {row[0]: (row[1], row[2]) for row in await cursor.fetchall()}

    async def reserve_canary_batch(
        self, providers: tuple[str, ...], batch_id: str, cooldown_sec: int, lease_sec: float,
    ) -> None:
        async with aiosqlite.connect(self.db_path) as conn:
            await conn.execute("BEGIN IMMEDIATE")
            try:
                now = datetime.now(timezone.utc)
                stamp = iso_utc(now)
                retry = 0
                for provider in providers:
                    async with conn.execute(
                        "SELECT started_at, lease_until FROM canary_reservations WHERE provider = ?", (provider,),
                    ) as cursor:
                        reservation = await cursor.fetchone()
                    if reservation and reservation[1] > stamp:
                        raise CanaryBusyError("Canary run in progress")
                    latest = await self._latest_attempt(conn, provider)
                    attempt = max(filter(None, (latest, reservation[0] if reservation else None)), default=None)
                    retry = max(retry, cooldown_remaining(attempt, now, cooldown_sec))
                if retry:
                    raise CanaryCooldownError(retry)
                expires = iso_utc(now + timedelta(seconds=lease_sec))
                await conn.executemany(
                    """
                    INSERT INTO canary_reservations(provider, batch_id, started_at, lease_until)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(provider) DO UPDATE SET batch_id=excluded.batch_id,
                        started_at=excluded.started_at, lease_until=excluded.lease_until
                    """,
                    [(provider, batch_id, stamp, expires) for provider in providers],
                )
                await conn.commit()
            except BaseException:
                await conn.rollback()
                raise

    async def release_canary_batch(self, batch_id: str) -> None:
        async with aiosqlite.connect(self.db_path) as conn:
            await conn.execute("DELETE FROM canary_reservations WHERE batch_id = ?", (batch_id,))
            await conn.commit()

    async def _get_telemetry_rows(self, sql: str, args: list[Any]) -> list[dict[str, Any]]:
        async with self.conn.execute(sql, args) as cursor:
            rows = [dict(row) for row in await cursor.fetchall()]
        for row in rows:
            row["meta"] = json.loads(row.pop("meta_json"))
        return rows

    # ---------------- Config ----------------

    async def load_config(self) -> MonitorConfig:
        cursor = await self.conn.execute("SELECT value FROM settings WHERE key = 'monitor_config'")
        row = await cursor.fetchone()
        if row:
            try:
                return MonitorConfig.model_validate_json(row["value"])
            except Exception:
                pass

        # Initialize sensible default using detected system proxy if present
        cfg = MonitorConfig()
        sys_proxy = detect_windows_system_proxy()
        if sys_proxy["enabled"] and sys_proxy["proxy_url"]:
            cfg.proxy_mode = "custom"
            cfg.proxy_url = sys_proxy["proxy_url"]
        else:
            cfg.proxy_mode = "system"
        await self.save_config(cfg)
        return cfg

    async def save_config(self, config: MonitorConfig) -> MonitorConfig:
        now = utc_now_iso()
        await self.conn.execute(
            """
            INSERT INTO settings(key, value, updated_at)
            VALUES('monitor_config', ?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
            """,
            (config.model_dump_json(), now),
        )
        await self.conn.commit()
        return config

    async def load_reset_signals_cache(self) -> dict[str, Any] | None:
        cursor = await self.conn.execute("SELECT value FROM settings WHERE key = 'x_reset_signals_cache'")
        row = await cursor.fetchone()
        if not row:
            return None
        try:
            data = json.loads(row["value"])
            return data if isinstance(data, dict) else None
        except (ValueError, TypeError):
            return None

    async def save_reset_signals_cache(self, payload: dict[str, Any]) -> None:
        now = utc_now_iso()
        await self.conn.execute(
            """
            INSERT INTO settings(key, value, updated_at)
            VALUES('x_reset_signals_cache', ?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
            """,
            (json.dumps(payload, ensure_ascii=False), now),
        )
        await self.conn.commit()

    # ---------------- Insert Records ----------------

    async def save_latency_round(self, record: dict[str, Any]) -> int:
        ts = record.get("ts") or utc_now_iso()
        cur = await self.conn.execute(
            """
            INSERT INTO latency_rounds(
                ts, proxy_avg_ms, proxy_jitter_ms, proxy_loss_pct,
                direct_avg_ms, direct_loss_pct, stability_score, status,
                exit_ip, cf_colo, details_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ts,
                record.get("proxy_avg_ms"),
                record.get("proxy_jitter_ms"),
                record.get("proxy_loss_pct"),
                record.get("direct_avg_ms"),
                record.get("direct_loss_pct"),
                record.get("stability_score"),
                record.get("status", "unknown"),
                record.get("exit_ip"),
                record.get("cf_colo"),
                json.dumps(record, ensure_ascii=False),
            ),
        )
        await self.conn.commit()
        return int(cur.lastrowid or 0)

    async def save_speed_test(self, record: dict[str, Any]) -> int:
        ts = record.get("ts") or utc_now_iso()
        cur = await self.conn.execute(
            """
            INSERT INTO speed_tests(
                ts, trigger, preset, download_mbps, upload_mbps,
                unloaded_ms, unloaded_jitter_ms, loaded_down_ms, loaded_up_ms,
                bufferbloat_grade, bytes_used, cf_colo, exit_ip, details_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ts,
                record.get("trigger", "manual"),
                record.get("preset", "standard"),
                record.get("download_mbps"),
                record.get("upload_mbps"),
                record.get("unloaded_ms"),
                record.get("unloaded_jitter_ms"),
                record.get("loaded_down_ms"),
                record.get("loaded_up_ms"),
                record.get("bufferbloat_grade"),
                int(record.get("bytes_used") or 0),
                record.get("cf_colo"),
                record.get("exit_ip"),
                json.dumps(record, ensure_ascii=False),
            ),
        )
        await self.conn.commit()
        return int(cur.lastrowid or 0)

    async def save_ip_report(self, record: dict[str, Any]) -> int:
        ts = record.get("ts") or utc_now_iso()
        cur = await self.conn.execute(
            """
            INSERT INTO ip_reports(
                ts, trigger, proxy_ipv4, proxy_ipv6, direct_ipv4,
                country_code, country, city, asn, org, isp, ip_type,
                is_native, purity_score, risk_level, dnsbl_listed, dnsbl_checked,
                details_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ts,
                record.get("trigger", "manual"),
                record.get("proxy_ipv4"),
                record.get("proxy_ipv6"),
                record.get("direct_ipv4"),
                record.get("country_code"),
                record.get("country"),
                record.get("city"),
                record.get("asn"),
                record.get("org"),
                record.get("isp"),
                record.get("ip_type"),
                record.get("is_native", -1),
                record.get("purity_score"),
                record.get("risk_level"),
                int(record.get("dnsbl_listed") or 0),
                int(record.get("dnsbl_checked") or 0),
                json.dumps(record, ensure_ascii=False),
            ),
        )
        await self.conn.commit()
        return int(cur.lastrowid or 0)

    async def save_dns_leak(self, record: dict[str, Any]) -> int:
        ts = record.get("ts") or utc_now_iso()
        cur = await self.conn.execute(
            """
            INSERT INTO dns_leaks(
                ts, trigger, verdict, leaked, proxy_ip, proxy_country,
                direct_ip, direct_country, proxy_dns_count, system_dns_count,
                details_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ts,
                record.get("trigger", "manual"),
                record.get("verdict", "unknown"),
                1 if record.get("leaked") else 0,
                record.get("proxy_ip"),
                record.get("proxy_country"),
                record.get("direct_ip"),
                record.get("direct_country"),
                int(record.get("proxy_dns_count") or 0),
                int(record.get("system_dns_count") or 0),
                json.dumps(record, ensure_ascii=False),
            ),
        )
        await self.conn.commit()
        return int(cur.lastrowid or 0)

    async def save_unlock_report(self, record: dict[str, Any]) -> int:
        ts = record.get("ts") or utc_now_iso()
        cur = await self.conn.execute(
            """
            INSERT INTO unlock_reports(ts, exit_ip, passed_count, total_count, details_json)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                ts,
                record.get("exit_ip"),
                int(record.get("passed_count") or 0),
                int(record.get("total_count") or 0),
                json.dumps(record, ensure_ascii=False),
            ),
        )
        await self.conn.commit()
        return int(cur.lastrowid or 0)

    async def save_ai_report(self, record: dict[str, Any]) -> int:
        ts = record.get("ts") or utc_now_iso()
        cur = await self.conn.execute(
            """
            INSERT INTO ai_reports(
                ts, overall_score, overall_grade,
                openai_score, claude_score, google_score, details_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ts,
                record.get("overall_score"),
                record.get("overall_grade"),
                (record.get("openai") or {}).get("score"),
                (record.get("claude") or {}).get("score"),
                (record.get("google_ai") or {}).get("score"),
                json.dumps(record, ensure_ascii=False),
            ),
        )
        await self.conn.commit()
        return int(cur.lastrowid or 0)

    async def save_gpt_degrade_check(self, record: dict[str, Any]) -> int:
        ts = record.get("ts") or utc_now_iso()
        codex = record.get("codex") or {}
        rl = codex.get("rate_limits") or {}
        cur = await self.conn.execute(
            """
            INSERT INTO gpt_degrade_checks(
                ts, trigger, overall_status, health_score, exit_ip, cf_colo,
                pow_difficulty_hex, pow_expected_hashes, pow_tier,
                avg_reasoning_pct, weekly_used_pct, primary_5h_used_pct, details_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ts,
                record.get("trigger", "manual"),
                record.get("overall_status", "unknown"),
                record.get("health_score"),
                record.get("exit_ip"),
                record.get("cf_colo"),
                record.get("pow_difficulty_hex"),
                record.get("pow_expected_hashes"),
                record.get("pow_tier"),
                codex.get("avg_main_reasoning_pct"),
                (rl.get("secondary_7d") or {}).get("used_percent"),
                (rl.get("primary_5h") or {}).get("used_percent"),
                json.dumps(record, ensure_ascii=False),
            ),
        )
        await self.conn.commit()
        return int(cur.lastrowid or 0)

    async def get_gpt_degrade_history(self, hours: float = 168.0, limit: int = 200) -> list[dict[str, Any]]:
        since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
        cur = await self.conn.execute(
            """
            SELECT id, ts, trigger, overall_status, health_score, exit_ip, cf_colo,
                   pow_difficulty_hex, pow_expected_hashes, pow_tier,
                   avg_reasoning_pct, weekly_used_pct, primary_5h_used_pct
            FROM gpt_degrade_checks
            WHERE ts >= ?
            ORDER BY ts ASC
            LIMIT ?
            """,
            (since, limit),
        )
        return [dict(r) for r in await cur.fetchall()]

    async def save_agy_degrade_check(self, record: dict[str, Any]) -> int:
        ts = record.get("ts") or utc_now_iso()
        cur = await self.conn.execute(
            """
            INSERT INTO agy_degrade_checks(
                ts, trigger, overall_status, health_score, google_country, google_captcha,
                latest_main_model, latest_main_effort, thinking_pct,
                burn_5h_weighted_m, cache_hit_5h_pct, cold_rebills_5h, details_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ts,
                record.get("trigger", "manual"),
                record.get("overall_status", "unknown"),
                record.get("health_score"),
                record.get("google_country"),
                1 if record.get("google_captcha") else 0,
                record.get("latest_main_model"),
                record.get("latest_main_effort"),
                record.get("thinking_pct"),
                record.get("burn_5h_weighted_m"),
                record.get("cache_hit_5h_pct"),
                int(record.get("cold_rebills_5h") or 0),
                json.dumps(record, ensure_ascii=False),
            ),
        )
        await self.conn.commit()
        return int(cur.lastrowid or 0)

    async def get_agy_degrade_history(self, hours: float = 168.0, limit: int = 200) -> list[dict[str, Any]]:
        since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
        cur = await self.conn.execute(
            """
            SELECT id, ts, trigger, overall_status, health_score, google_country, google_captcha,
                   latest_main_model, latest_main_effort, thinking_pct,
                   burn_5h_weighted_m, cache_hit_5h_pct, cold_rebills_5h
            FROM agy_degrade_checks
            WHERE ts >= ?
            ORDER BY ts ASC
            LIMIT ?
            """,
            (since, limit),
        )
        return [dict(r) for r in await cur.fetchall()]

    async def save_agy_quota_snapshot(self, snap: dict[str, Any]) -> int:
        idem = make_event_key("agy_snapshot", snap["idempotency_key"]) if snap.get("idempotency_key") else uuid.uuid4().hex
        snap = _quota_snapshot_projection(snap)
        ts = snap.get("ts") or utc_now_iso()
        w_type = snap.get("window_type", "5h")
        rem = float(snap.get("remaining_pct") or 0.0)
        payload_json = json.dumps(snap, ensure_ascii=False)

        await self.conn.execute(
            """
            INSERT INTO agy_quota_snapshots(
                ts, window_type, remaining_pct, used_pct, minutes_to_reset,
                window_start_ts, measured_turns, measured_tokens, measured_usd,
                usd_per_pct, implied_full_usd, details_json, idempotency_key
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(idempotency_key) WHERE idempotency_key IS NOT NULL DO NOTHING
            """,
            (
                ts,
                w_type,
                rem,
                100.0 - rem,
                snap.get("minutes_to_reset"),
                snap.get("window_start_ts", ts),
                int(snap.get("measured_turns") or 0),
                int(snap.get("measured_tokens") or 0),
                float(snap.get("measured_usd") or 0.0),
                snap.get("usd_per_pct"),
                snap.get("implied_full_usd"),
                payload_json,
                idem,
            ),
        )
        await self.conn.commit()
        async with self.conn.execute("SELECT id FROM agy_quota_snapshots WHERE idempotency_key = ?", (idem,)) as cur:
            row = await cur.fetchone()
        return int(row["id"])

    async def find_agy_quota_snapshot(self, idempotency_key: str) -> dict[str, Any] | None:
        idem = make_event_key("agy_snapshot", idempotency_key)
        async with self.conn.execute(
            "SELECT * FROM agy_quota_snapshots WHERE idempotency_key = ?", (idem,)
        ) as cur:
            row = await cur.fetchone()
        return self._read_agy_quota_snapshot(row) if row else None

    @staticmethod
    def _read_agy_quota_snapshot(row: aiosqlite.Row) -> dict[str, Any]:
        core = {field: row[field] for field in (
            "ts", "window_type", "remaining_pct", "used_pct", "minutes_to_reset", "window_start_ts",
            "measured_turns", "measured_tokens", "measured_usd", "usd_per_pct", "implied_full_usd",
        )}
        return {**_quota_snapshot_projection({**json.loads(row["details_json"]), **core}), "id": row["id"]}

    async def get_agy_quota_snapshot(self, snap_id: int) -> dict[str, Any] | None:
        async with self.conn.execute("SELECT * FROM agy_quota_snapshots WHERE id = ?", (snap_id,)) as cur:
            row = await cur.fetchone()
        return self._read_agy_quota_snapshot(row) if row else None

    async def clear_all_agy_quota_snapshots(self) -> int:
        cur = await self.conn.execute("DELETE FROM agy_quota_snapshots")
        await self.conn.commit()
        return int(cur.rowcount or 0)

    async def get_agy_quota_snapshots(self, limit: int = 50) -> list[dict[str, Any]]:
        cur = await self.conn.execute(
            "SELECT * FROM agy_quota_snapshots ORDER BY ts DESC, id DESC LIMIT ?",
            (limit,),
        )
        return [self._read_agy_quota_snapshot(row) for row in await cur.fetchall()]

    async def delete_agy_quota_snapshot(self, snap_id: int) -> bool:
        cur = await self.conn.execute("DELETE FROM agy_quota_snapshots WHERE id = ?", (snap_id,))
        await self.conn.commit()
        return (cur.rowcount or 0) > 0

    async def add_event(
        self,
        severity: str,
        category: str,
        title: str,
        message: str,
        meta: dict[str, Any] | None = None,
    ) -> int:
        ts = utc_now_iso()
        cur = await self.conn.execute(
            """
            INSERT INTO events(ts, severity, category, title, message, meta_json)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (ts, severity, category, title, message, json.dumps(meta or {}, ensure_ascii=False)),
        )
        await self.conn.commit()
        return int(cur.lastrowid or 0)

    # ---------------- Queries & Aggregations ----------------

    async def _latest_json(self, table: str) -> dict[str, Any] | None:
        cur = await self.conn.execute(f"SELECT id, details_json FROM {table} ORDER BY id DESC LIMIT 1")
        row = await cur.fetchone()
        if not row:
            return None
        data = json.loads(row["details_json"])
        data["id"] = row["id"]
        return data

    async def get_latency_history(self, hours: float = 24.0, limit: int = 1000) -> list[dict[str, Any]]:
        since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
        cur = await self.conn.execute(
            """
            SELECT id, ts, proxy_avg_ms, proxy_jitter_ms, proxy_loss_pct,
                   direct_avg_ms, direct_loss_pct, stability_score, status,
                   exit_ip, cf_colo, details_json
            FROM latency_rounds
            WHERE ts >= ?
            ORDER BY ts ASC
            LIMIT ?
            """,
            (since, limit),
        )
        rows = await cur.fetchall()
        out = []
        for r in rows:
            details = json.loads(r["details_json"])
            out.append(
                {
                    "id": r["id"],
                    "ts": r["ts"],
                    "proxy_avg_ms": r["proxy_avg_ms"],
                    "proxy_jitter_ms": r["proxy_jitter_ms"],
                    "proxy_loss_pct": r["proxy_loss_pct"],
                    "direct_avg_ms": r["direct_avg_ms"],
                    "direct_loss_pct": r["direct_loss_pct"],
                    "stability_score": r["stability_score"],
                    "status": r["status"],
                    "exit_ip": r["exit_ip"],
                    "cf_colo": r["cf_colo"],
                    "targets": details.get("targets", []),
                }
            )
        return out

    async def get_speed_history(self, limit: int = 50) -> list[dict[str, Any]]:
        cur = await self.conn.execute(
            "SELECT id, details_json FROM speed_tests ORDER BY id DESC LIMIT ?",
            (limit,),
        )
        rows = await cur.fetchall()
        out = []
        for r in rows:
            d = json.loads(r["details_json"])
            d["id"] = r["id"]
            out.append(d)
        return list(reversed(out))

    async def get_ip_history(self, limit: int = 50) -> list[dict[str, Any]]:
        cur = await self.conn.execute(
            """
            SELECT id, ts, trigger, proxy_ipv4, proxy_ipv6, direct_ipv4,
                   country_code, country, city, asn, org, isp, ip_type,
                   is_native, purity_score, risk_level, dnsbl_listed, dnsbl_checked
            FROM ip_reports
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,),
        )
        return [dict(r) for r in await cur.fetchall()]

    async def get_dns_history(self, limit: int = 30) -> list[dict[str, Any]]:
        cur = await self.conn.execute(
            "SELECT id, details_json FROM dns_leaks ORDER BY id DESC LIMIT ?",
            (limit,),
        )
        rows = await cur.fetchall()
        out = []
        for r in rows:
            d = json.loads(r["details_json"])
            d["id"] = r["id"]
            out.append(d)
        return out

    async def get_events(self, limit: int = 80) -> list[dict[str, Any]]:
        cur = await self.conn.execute(
            "SELECT id, ts, severity, category, title, message, meta_json FROM events ORDER BY id DESC LIMIT ?",
            (limit,),
        )
        rows = await cur.fetchall()
        out = []
        for r in rows:
            out.append(
                {
                    "id": r["id"],
                    "ts": r["ts"],
                    "severity": r["severity"],
                    "category": r["category"],
                    "title": r["title"],
                    "message": r["message"],
                    "meta": json.loads(r["meta_json"] or "{}"),
                }
            )
        return out

    async def get_last_known_exit_ip(self) -> str | None:
        cur = await self.conn.execute(
            "SELECT proxy_ipv4 FROM ip_reports WHERE proxy_ipv4 IS NOT NULL AND proxy_ipv4 != '' ORDER BY id DESC LIMIT 1"
        )
        row = await cur.fetchone()
        if row:
            return row["proxy_ipv4"]
        cur2 = await self.conn.execute(
            "SELECT exit_ip FROM latency_rounds WHERE exit_ip IS NOT NULL AND exit_ip != '' ORDER BY id DESC LIMIT 1"
        )
        row2 = await cur2.fetchone()
        return row2["exit_ip"] if row2 else None

    async def get_stats_summary(self, hours: float = 24.0) -> dict[str, Any]:
        since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
        cur = await self.conn.execute(
            """
            SELECT proxy_avg_ms, proxy_jitter_ms, proxy_loss_pct, stability_score, status, exit_ip
            FROM latency_rounds
            WHERE ts >= ?
            """,
            (since,),
        )
        rows = await cur.fetchall()
        total = len(rows)
        latencies = [r["proxy_avg_ms"] for r in rows if r["proxy_avg_ms"] is not None]
        jitters = [r["proxy_jitter_ms"] for r in rows if r["proxy_jitter_ms"] is not None]
        losses = [r["proxy_loss_pct"] for r in rows if r["proxy_loss_pct"] is not None]
        scores = [r["stability_score"] for r in rows if r["stability_score"] is not None]
        healthy = sum(1 for r in rows if r["status"] in ("healthy", "degraded"))
        outages = sum(1 for r in rows if r["status"] == "down")
        unique_ips = sorted({r["exit_ip"] for r in rows if r["exit_ip"]})

        p95 = None
        if latencies:
            sorted_l = sorted(latencies)
            idx = min(len(sorted_l) - 1, int(round(0.95 * (len(sorted_l) - 1))))
            p95 = round(sorted_l[idx], 1)

        cur_bytes = await self.conn.execute("SELECT COALESCE(SUM(bytes_used), 0) AS total_bytes FROM speed_tests")
        total_bytes = int((await cur_bytes.fetchone())["total_bytes"] or 0)

        cur_drift = await self.conn.execute(
            "SELECT COUNT(*) AS cnt FROM events WHERE category = 'ip_drift' AND ts >= ?",
            (since,),
        )
        ip_changes = int((await cur_drift.fetchone())["cnt"] or 0)

        return {
            "window_hours": hours,
            "samples": total,
            "uptime_pct": round((healthy / total) * 100.0, 2) if total else None,
            "outage_count": outages,
            "avg_latency_ms": round(statistics.mean(latencies), 1) if latencies else None,
            "p95_latency_ms": p95,
            "min_latency_ms": round(min(latencies), 1) if latencies else None,
            "max_latency_ms": round(max(latencies), 1) if latencies else None,
            "avg_jitter_ms": round(statistics.mean(jitters), 1) if jitters else None,
            "avg_loss_pct": round(statistics.mean(losses), 2) if losses else None,
            "avg_stability_score": round(statistics.mean(scores), 1) if scores else None,
            "unique_exit_ips": unique_ips,
            "ip_changes": ip_changes,
            "total_speedtest_bytes": total_bytes,
        }

    async def get_overview(self) -> dict[str, Any]:
        latest_latency = await self._latest_json("latency_rounds")
        latest_speed = await self._latest_json("speed_tests")
        latest_ip = await self._latest_json("ip_reports")
        latest_dns = await self._latest_json("dns_leaks")
        latest_unlock = await self._latest_json("unlock_reports")
        latest_ai = await self._latest_json("ai_reports")
        latest_gpt_degrade = await self._latest_json("gpt_degrade_checks")
        latest_agy_degrade = await self._latest_json("agy_degrade_checks")
        stats_24h = await self.get_stats_summary(hours=24.0)
        stats_1h = await self.get_stats_summary(hours=1.0)
        events = await self.get_events(limit=30)

        return {
            "latest_latency": latest_latency,
            "latest_speed": latest_speed,
            "latest_ip": latest_ip,
            "latest_dns": latest_dns,
            "latest_unlock": latest_unlock,
            "latest_ai": latest_ai,
            "latest_gpt_degrade": latest_gpt_degrade,
            "latest_agy_degrade": latest_agy_degrade,
            "stats_1h": stats_1h,
            "stats_24h": stats_24h,
            "events": events,
        }

    async def prune_old_records(self, retention_days: int) -> None:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).isoformat(timespec="seconds")
        for table in ("latency_rounds", "speed_tests", "ip_reports", "dns_leaks", "unlock_reports", "ai_reports", "gpt_degrade_checks", "agy_degrade_checks", "events"):
            await self.conn.execute(f"DELETE FROM {table} WHERE ts < ?", (cutoff,))
        await self.conn.commit()
