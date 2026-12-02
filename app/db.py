"""SQLite 持久化：数据日版本、行程明细、试算快照、签发包记录。

设计要点：
- datasets.revision 每次成功导入/整份替换 +1，是“换表是否先于签发”的判据；
- trials 保存试算时刻的 revision 与保留行快照（rows_json），旧试算可被标记 stale；
- issues 记录制包状态机 packaging -> succeeded/failed；
- 部分唯一索引保证“每个数据日至多一份成功包”和“同一日至多一个在制包”。
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from . import config

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS datasets (
    date            TEXT PRIMARY KEY,
    revision        INTEGER NOT NULL,
    content_sha256  TEXT NOT NULL,
    row_count       INTEGER NOT NULL,
    source_filename TEXT,
    imported_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trips (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    date             TEXT NOT NULL,
    seq              INTEGER NOT NULL,
    rider_id         TEXT NOT NULL,
    station          TEXT NOT NULL,
    district         TEXT NOT NULL,
    departure_utc    TEXT NOT NULL,
    bucket_15m       TEXT NOT NULL,
    bucket_60m       TEXT NOT NULL,
    duration_seconds REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_trips_date_seq ON trips(date, seq);

CREATE TABLE IF NOT EXISTS trials (
    id              TEXT PRIMARY KEY,
    date            TEXT NOT NULL,
    revision        INTEGER NOT NULL,
    location_type   TEXT NOT NULL,
    bucket_minutes  INTEGER NOT NULL,
    total_rows      INTEGER NOT NULL,
    retained_rows   INTEGER NOT NULL,
    removed_rows    INTEGER NOT NULL,
    groups_json     TEXT NOT NULL,
    rows_json       TEXT NOT NULL,
    stale           INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_trials_date ON trials(date, created_at);

CREATE TABLE IF NOT EXISTS issues (
    package_id       TEXT PRIMARY KEY,
    trial_id         TEXT NOT NULL,
    date             TEXT NOT NULL,
    revision         INTEGER NOT NULL,
    status           TEXT NOT NULL,              -- packaging | succeeded | failed
    failure_code     TEXT,
    failure_message  TEXT,
    row_count        INTEGER,
    content_sha256   TEXT,
    byte_size        INTEGER,
    file_name        TEXT,
    created_at       TEXT NOT NULL,
    started_at       TEXT,
    finished_at      TEXT
);
CREATE INDEX IF NOT EXISTS idx_issues_date ON issues(date, created_at);
CREATE UNIQUE INDEX IF NOT EXISTS uq_issue_day_success
    ON issues(date) WHERE status = 'succeeded';
CREATE UNIQUE INDEX IF NOT EXISTS uq_issue_day_packaging
    ON issues(date) WHERE status = 'packaging';
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def connect() -> sqlite3.Connection:
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(config.DB_PATH), timeout=10, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def transaction() -> Iterator[sqlite3.Connection]:
    conn = connect()
    try:
        conn.executescript(SCHEMA)  # 幂等；首次建表
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with transaction() as conn:
        conn.execute("SELECT 1")


# ---------------------------------------------------------------- datasets

def get_dataset(date: str) -> dict[str, Any] | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM datasets WHERE date = ?", (date,)
        ).fetchone()
        return dict(row) if row else None


def list_datasets() -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM datasets ORDER BY date DESC"
        ).fetchall()
        return [dict(r) for r in rows]


def replace_dataset(
    date: str,
    trips: list[Any],
    content_sha256: str,
    row_count: int,
    source_filename: str | None,
) -> dict[str, Any]:
    """整份替换某 UTC 日的行程表；返回新的 dataset 元数据。

    在一个事务内完成：revision+1、覆盖 trips、把该日所有未失效试算标记 stale。
    """
    with transaction() as conn:
        old = conn.execute(
            "SELECT revision FROM datasets WHERE date = ?", (date,)
        ).fetchone()
        revision = int(old["revision"]) + 1 if old else 1
        imported_at = now_iso()
        conn.execute(
            """
            INSERT INTO datasets(date, revision, content_sha256, row_count,
                                 source_filename, imported_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(date) DO UPDATE SET
                revision = excluded.revision,
                content_sha256 = excluded.content_sha256,
                row_count = excluded.row_count,
                source_filename = excluded.source_filename,
                imported_at = excluded.imported_at
            """,
            (date, revision, content_sha256, row_count, source_filename, imported_at),
        )
        conn.execute("DELETE FROM trips WHERE date = ?", (date,))
        conn.executemany(
            """
            INSERT INTO trips(date, seq, rider_id, station, district,
                              departure_utc, bucket_15m, bucket_60m, duration_seconds)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [t.as_db_tuple(date, i) for i, t in enumerate(trips)],
        )
        # 换表生效：该日旧试算全部作废（无论是否已用于签发）
        conn.execute(
            "UPDATE trials SET stale = 1 WHERE date = ? AND stale = 0", (date,)
        )
        row = conn.execute(
            "SELECT * FROM datasets WHERE date = ?", (date,)
        ).fetchone()
        return dict(row)


def list_trips(date: str) -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT rider_id, station, district, departure_utc, bucket_15m, "
            "bucket_60m, duration_seconds, seq FROM trips "
            "WHERE date = ? ORDER BY seq",
            (date,),
        ).fetchall()
        return [dict(r) for r in rows]


# ---------------------------------------------------------------- trials

def create_trial(
    trial_id: str,
    date: str,
    revision: int,
    location_type: str,
    bucket_minutes: int,
    result: dict[str, Any],
) -> dict[str, Any]:
    with transaction() as conn:
        conn.execute(
            """
            INSERT INTO trials(id, date, revision, location_type, bucket_minutes,
                               total_rows, retained_rows, removed_rows,
                               groups_json, rows_json, stale, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (
                trial_id,
                date,
                revision,
                location_type,
                bucket_minutes,
                result["total_rows"],
                result["retained_rows"],
                result["removed_rows"],
                json.dumps(result["groups"], ensure_ascii=False),
                json.dumps(result["output_rows"], ensure_ascii=False),
                now_iso(),
            ),
        )
    return get_trial(trial_id)  # type: ignore[return-value]


def get_trial(trial_id: str) -> dict[str, Any] | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM trials WHERE id = ?", (trial_id,)).fetchone()
        return dict(row) if row else None


def list_trials(date: str) -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM trials WHERE date = ? ORDER BY created_at DESC", (date,)
        ).fetchall()
        return [dict(r) for r in rows]


def mark_trial_stale(trial_id: str) -> None:
    with transaction() as conn:
        conn.execute("UPDATE trials SET stale = 1 WHERE id = ?", (trial_id,))


def trial_output_rows(trial: dict[str, Any]) -> list[dict[str, Any]]:
    return json.loads(trial["rows_json"])


def trial_groups(trial: dict[str, Any]) -> list[dict[str, Any]]:
    return json.loads(trial["groups_json"])


# ---------------------------------------------------------------- issues

def create_issue(
    package_id: str, trial_id: str, date: str, revision: int
) -> dict[str, Any]:
    with transaction() as conn:
        conn.execute(
            """
            INSERT INTO issues(package_id, trial_id, date, revision, status,
                               created_at)
            VALUES (?, ?, ?, ?, 'packaging', ?)
            """,
            (package_id, trial_id, date, revision, now_iso()),
        )
    return get_issue(package_id)  # type: ignore[return-value]


def get_issue(package_id: str) -> dict[str, Any] | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM issues WHERE package_id = ?", (package_id,)
        ).fetchone()
        return dict(row) if row else None


def list_issues(date: str) -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM issues WHERE date = ? ORDER BY created_at DESC", (date,)
        ).fetchall()
        return [dict(r) for r in rows]


def get_packaging_issue(date: str) -> dict[str, Any] | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM issues WHERE date = ? AND status = 'packaging' "
            "ORDER BY created_at LIMIT 1",
            (date,),
        ).fetchone()
        return dict(row) if row else None


def get_succeeded_issue(date: str) -> dict[str, Any] | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM issues WHERE date = ? AND status = 'succeeded' "
            "ORDER BY finished_at DESC LIMIT 1",
            (date,),
        ).fetchone()
        return dict(row) if row else None


def mark_issue_started(package_id: str) -> None:
    with transaction() as conn:
        conn.execute(
            "UPDATE issues SET started_at = ? WHERE package_id = ? AND started_at IS NULL",
            (now_iso(), package_id),
        )


def succeed_issue(
    package_id: str,
    row_count: int,
    content_sha256: str,
    byte_size: int,
    file_name: str,
) -> None:
    with transaction() as conn:
        conn.execute(
            """
            UPDATE issues
               SET status = 'succeeded', row_count = ?, content_sha256 = ?,
                   byte_size = ?, file_name = ?, finished_at = ?
             WHERE package_id = ?
            """,
            (row_count, content_sha256, byte_size, file_name, now_iso(), package_id),
        )


def fail_issue(package_id: str, code: str, message: str) -> None:
    with transaction() as conn:
        conn.execute(
            """
            UPDATE issues
               SET status = 'failed', failure_code = ?, failure_message = ?,
                   finished_at = ?
             WHERE package_id = ?
            """,
            (code, message, now_iso(), package_id),
        )


# ---------------------------------------------------------------- reset

def delete_day(date: str) -> dict[str, int]:
    """演示/维护用：删除某 UTC 日的全部数据（表、试算、签发记录）。"""
    with transaction() as conn:
        counts = {
            "datasets": conn.execute(
                "SELECT COUNT(*) c FROM datasets WHERE date = ?", (date,)
            ).fetchone()["c"],
            "trips": conn.execute(
                "SELECT COUNT(*) c FROM trips WHERE date = ?", (date,)
            ).fetchone()["c"],
            "trials": conn.execute(
                "SELECT COUNT(*) c FROM trials WHERE date = ?", (date,)
            ).fetchone()["c"],
            "issues": conn.execute(
                "SELECT COUNT(*) c FROM issues WHERE date = ?", (date,)
            ).fetchone()["c"],
        }
        conn.execute("DELETE FROM issues WHERE date = ?", (date,))
        conn.execute("DELETE FROM trials WHERE date = ?", (date,))
        conn.execute("DELETE FROM trips WHERE date = ?", (date,))
        conn.execute("DELETE FROM datasets WHERE date = ?", (date,))
    return counts


def package_file_path(file_name: str) -> Path:
    return config.PACKAGES_DIR / file_name
