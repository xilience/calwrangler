"""SQLite WAL runtime state store for CalWrangler (synced events, flags, runs, diffs, OAuth tokens)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from calwrangler.models import SyncRunReport

SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS synced_events (
    destination_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    stable_key TEXT NOT NULL,
    external_event_id TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    start_iso TEXT NOT NULL,
    end_iso TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (destination_id, source_id, stable_key)
);

CREATE INDEX IF NOT EXISTS idx_synced_dest ON synced_events(destination_id);

CREATE TABLE IF NOT EXISTS source_flags (
    source_id TEXT PRIMARY KEY,
    volatile_uid INTEGER NOT NULL DEFAULT 0,
    last_sync_at TEXT,
    last_status TEXT,
    last_error TEXT,
    last_fetched INTEGER DEFAULT 0,
    last_kept INTEGER DEFAULT 0,
    last_duration_ms INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS sync_runs (
    run_id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    dry_run INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    added INTEGER NOT NULL DEFAULT 0,
    modified INTEGER NOT NULL DEFAULT 0,
    removed INTEGER NOT NULL DEFAULT 0,
    errors_json TEXT NOT NULL DEFAULT '[]',
    stats_json TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS sync_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    destination_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    change_type TEXT NOT NULL,
    stable_key TEXT NOT NULL,
    summary TEXT NOT NULL,
    start_iso TEXT NOT NULL,
    end_iso TEXT NOT NULL,
    field_diffs_json TEXT NOT NULL DEFAULT '{}',
    FOREIGN KEY (run_id) REFERENCES sync_runs(run_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_changes_run ON sync_changes(run_id);

CREATE TABLE IF NOT EXISTS oauth_tokens (
    account_key TEXT PRIMARY KEY,
    token_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


@dataclass(slots=True)
class SyncedEventRecord:
    destination_id: str
    source_id: str
    stable_key: str
    external_event_id: str
    content_hash: str
    snapshot: dict[str, Any]
    start_iso: str
    end_iso: str
    updated_at: str


class StateStore:
    """Thread-safe SQLite store for sync state and history."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)

    def get_source_events(
        self, destination_id: str, source_id: str
    ) -> dict[str, SyncedEventRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT destination_id, source_id, stable_key, external_event_id,
                       content_hash, snapshot_json, start_iso, end_iso, updated_at
                FROM synced_events
                WHERE destination_id = ? AND source_id = ?
                """,
                (destination_id, source_id),
            ).fetchall()
        out: dict[str, SyncedEventRecord] = {}
        for r in rows:
            out[r["stable_key"]] = SyncedEventRecord(
                destination_id=r["destination_id"],
                source_id=r["source_id"],
                stable_key=r["stable_key"],
                external_event_id=r["external_event_id"],
                content_hash=r["content_hash"],
                snapshot=json.loads(r["snapshot_json"]),
                start_iso=r["start_iso"],
                end_iso=r["end_iso"],
                updated_at=r["updated_at"],
            )
        return out

    def get_destination_events(self, destination_id: str) -> list[SyncedEventRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT destination_id, source_id, stable_key, external_event_id,
                       content_hash, snapshot_json, start_iso, end_iso, updated_at
                FROM synced_events
                WHERE destination_id = ?
                ORDER BY start_iso ASC
                """,
                (destination_id,),
            ).fetchall()
        return [
            SyncedEventRecord(
                destination_id=r["destination_id"],
                source_id=r["source_id"],
                stable_key=r["stable_key"],
                external_event_id=r["external_event_id"],
                content_hash=r["content_hash"],
                snapshot=json.loads(r["snapshot_json"]),
                start_iso=r["start_iso"],
                end_iso=r["end_iso"],
                updated_at=r["updated_at"],
            )
            for r in rows
        ]

    def migrate_event_keys(
        self, destination_id: str, source_id: str, key_map: dict[str, str]
    ) -> None:
        if not key_map:
            return
        now = datetime.now(UTC).isoformat()
        with self._connect() as conn:
            for old_key, new_key in key_map.items():
                if old_key == new_key:
                    continue
                exists_new = conn.execute(
                    "SELECT 1 FROM synced_events WHERE destination_id=? AND source_id=? AND stable_key=?",
                    (destination_id, source_id, new_key),
                ).fetchone()
                if exists_new:
                    continue
                conn.execute(
                    """
                    UPDATE synced_events
                    SET stable_key = ?, updated_at = ?
                    WHERE destination_id = ? AND source_id = ? AND stable_key = ?
                    """,
                    (new_key, now, destination_id, source_id, old_key),
                )

    def upsert_synced_event(
        self,
        destination_id: str,
        source_id: str,
        stable_key: str,
        external_event_id: str,
        content_hash: str,
        snapshot: dict[str, Any],
        start_iso: str,
        end_iso: str,
    ) -> None:
        now = datetime.now(UTC).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO synced_events (
                    destination_id, source_id, stable_key, external_event_id,
                    content_hash, snapshot_json, start_iso, end_iso, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(destination_id, source_id, stable_key) DO UPDATE SET
                    external_event_id = excluded.external_event_id,
                    content_hash = excluded.content_hash,
                    snapshot_json = excluded.snapshot_json,
                    start_iso = excluded.start_iso,
                    end_iso = excluded.end_iso,
                    updated_at = excluded.updated_at
                """,
                (
                    destination_id,
                    source_id,
                    stable_key,
                    external_event_id,
                    content_hash,
                    json.dumps(snapshot, ensure_ascii=False),
                    start_iso,
                    end_iso,
                    now,
                ),
            )

    def delete_synced_event(
        self, destination_id: str, source_id: str, stable_key: str
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM synced_events WHERE destination_id=? AND source_id=? AND stable_key=?",
                (destination_id, source_id, stable_key),
            )

    def is_source_volatile(self, source_id: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT volatile_uid FROM source_flags WHERE source_id=?", (source_id,)
            ).fetchone()
        return bool(row and row["volatile_uid"])

    def update_source_status(
        self,
        source_id: str,
        *,
        volatile_uid: bool | None = None,
        status: str,
        error: str | None,
        fetched: int,
        kept: int,
        duration_ms: int,
    ) -> None:
        now = datetime.now(UTC).isoformat()
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT volatile_uid FROM source_flags WHERE source_id=?", (source_id,)
            ).fetchone()
            v_flag = int(volatile_uid) if volatile_uid is not None else int(
                bool(existing and existing["volatile_uid"])
            )
            conn.execute(
                """
                INSERT INTO source_flags (
                    source_id, volatile_uid, last_sync_at, last_status,
                    last_error, last_fetched, last_kept, last_duration_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_id) DO UPDATE SET
                    volatile_uid = MAX(source_flags.volatile_uid, excluded.volatile_uid),
                    last_sync_at = excluded.last_sync_at,
                    last_status = excluded.last_status,
                    last_error = excluded.last_error,
                    last_fetched = excluded.last_fetched,
                    last_kept = excluded.last_kept,
                    last_duration_ms = excluded.last_duration_ms
                """,
                (source_id, v_flag, now, status, error, fetched, kept, duration_ms),
            )

    def get_all_source_statuses(self) -> dict[str, dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM source_flags").fetchall()
        return {r["source_id"]: dict(r) for r in rows}

    def record_sync_run(self, report: SyncRunReport, retention: int = 200) -> None:
        stats_payload = [
            {
                "source_id": s.source_id,
                "destination_id": s.destination_id,
                "fetched": s.fetched_count,
                "filtered": s.filtered_count,
                "kept": s.kept_count,
                "added": s.added,
                "modified": s.modified,
                "removed": s.removed,
                "unchanged": s.unchanged,
                "volatile_uid_detected": s.volatile_uid_detected,
                "warnings": s.warnings,
                "error": s.error,
                "duration_ms": s.duration_ms,
            }
            for s in report.source_stats
        ]
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO sync_runs (
                    run_id, started_at, finished_at, dry_run, status,
                    added, modified, removed, errors_json, stats_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    report.run_id,
                    report.started_at,
                    report.finished_at,
                    int(report.dry_run),
                    report.status,
                    report.total_added,
                    report.total_modified,
                    report.total_removed,
                    json.dumps(report.errors, ensure_ascii=False),
                    json.dumps(stats_payload, ensure_ascii=False),
                ),
            )
            for ch in report.changes:
                conn.execute(
                    """
                    INSERT INTO sync_changes (
                        run_id, destination_id, source_id, change_type,
                        stable_key, summary, start_iso, end_iso, field_diffs_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        report.run_id,
                        ch.destination_id,
                        ch.source_id,
                        ch.change_type.value,
                        ch.stable_key,
                        ch.summary,
                        ch.start_iso,
                        ch.end_iso,
                        json.dumps(ch.field_diffs, ensure_ascii=False),
                    ),
                )
            # Prune old runs beyond retention
            conn.execute(
                """
                DELETE FROM sync_runs
                WHERE run_id NOT IN (
                    SELECT run_id FROM sync_runs ORDER BY started_at DESC LIMIT ?
                )
                """,
                (retention,),
            )

    def get_recent_runs(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM sync_runs ORDER BY started_at DESC LIMIT ?", (limit,)
            ).fetchall()
        runs = []
        for r in rows:
            d = dict(r)
            d["errors"] = json.loads(d.pop("errors_json") or "[]")
            d["stats"] = json.loads(d.pop("stats_json") or "[]")
            d["dry_run"] = bool(d["dry_run"])
            runs.append(d)
        return runs

    def get_run_changes(self, run_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM sync_changes WHERE run_id=? ORDER BY id ASC", (run_id,)
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["field_diffs"] = json.loads(d.pop("field_diffs_json") or "{}")
            out.append(d)
        return out

    def get_recent_changes(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT c.*, r.started_at AS run_started_at, r.dry_run
                FROM sync_changes c
                JOIN sync_runs r ON c.run_id = r.run_id
                ORDER BY c.id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["field_diffs"] = json.loads(d.pop("field_diffs_json") or "{}")
            d["dry_run"] = bool(d["dry_run"])
            out.append(d)
        return out

    def save_oauth_token(self, account_key: str, token_data: dict[str, Any]) -> None:
        now = datetime.now(UTC).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO oauth_tokens (account_key, token_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(account_key) DO UPDATE SET
                    token_json = excluded.token_json,
                    updated_at = excluded.updated_at
                """,
                (account_key, json.dumps(token_data), now),
            )

    def get_oauth_token(self, account_key: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT token_json FROM oauth_tokens WHERE account_key=?", (account_key,)
            ).fetchone()
        return json.loads(row["token_json"]) if row else None

    def count_destination_events(self) -> dict[str, int]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT destination_id, COUNT(*) AS cnt FROM synced_events GROUP BY destination_id"
            ).fetchall()
        return {r["destination_id"]: int(r["cnt"]) for r in rows}
