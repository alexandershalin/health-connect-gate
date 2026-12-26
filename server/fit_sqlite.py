"""Compact SQLite storage for parsed FIT workouts (stdlib only).

Separate database from ``health_sync.sqlite3``. Neutral schema suitable for
Zepp, Garmin, Coros, Suunto, Wahoo, and other FIT-producing devices.

Security and durability:
* ``application_id = 0x46495457`` (ASCII ``FITW``)
* ``WAL`` journal mode, ``foreign_keys = ON``, ``busy_timeout = 5000``
* ``0600`` file permissions enforced on create/open and backups
* One file = one ``BEGIN IMMEDIATE`` transaction (``sessions`` + ``hr_samples`` + ``ingest_files``)
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

try:
    from .fit_parser import FitParseError, FitWorkout, parse_fit
except ImportError:
    from fit_parser import FitParseError, FitWorkout, parse_fit  # type: ignore[no-redef]

APPLICATION_ID = 0x46495457  # "FITW"
SCHEMA_VERSION = 1
DB_MODE = 0o600
DUP_START_TOLERANCE_MS = 5000
DUP_DUR_TOLERANCE_S = 5.0

VALID_STATUSES = frozenset({
    "ok",
    "empty",
    "corrupt",
    "duplicate_content",
    "duplicate_session",
    "error",
})

REQUIRED_TABLES = frozenset({"ingest_files", "sessions", "hr_samples"})

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS ingest_files (
    source_key TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    remote_id TEXT,
    filename TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    remote_mtime TEXT,
    sha256 TEXT,
    status TEXT NOT NULL,
    error_detail TEXT,
    canonical_session_id TEXT,
    first_seen_utc TEXT NOT NULL,
    processed_utc TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ingest_sha256 ON ingest_files(sha256);
CREATE INDEX IF NOT EXISTS idx_ingest_status ON ingest_files(status);

CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    manufacturer TEXT,
    product TEXT,
    filename TEXT NOT NULL,
    start_utc TEXT,
    start_ms INTEGER,
    dur_s REAL,
    sport TEXT,
    sub_sport TEXT,
    total_calories INTEGER,
    distance_m REAL,
    avg_hr REAL,
    max_hr INTEGER,
    min_hr INTEGER,
    hr_points INTEGER NOT NULL DEFAULT 0,
    training_effect REAL,
    raw_size INTEGER NOT NULL,
    imported_at TEXT NOT NULL,
    hr_zone_ms_json TEXT,
    anaerobic_te REAL,
    avg_speed_mps REAL,
    max_speed_mps REAL,
    total_ascent_m INTEGER,
    total_descent_m INTEGER,
    avg_alt_m REAL,
    max_alt_m REAL,
    min_alt_m REAL
);

CREATE INDEX IF NOT EXISTS idx_sessions_start_ms ON sessions(start_ms);

CREATE TABLE IF NOT EXISTS hr_samples (
    session_id TEXT NOT NULL,
    ts_ms INTEGER NOT NULL,
    hr INTEGER NOT NULL,
    PRIMARY KEY (session_id, ts_ms),
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
) WITHOUT ROWID;
"""


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _chmod_0600(path: Path) -> None:
    try:
        if path.exists():
            os.chmod(path, DB_MODE)
    except OSError:
        pass


def _chmod_db_files(path: Path) -> None:
    _chmod_0600(path)
    for suffix in ("-wal", "-shm"):
        _chmod_0600(Path(str(path) + suffix))


@dataclass(slots=True)
class IngestResult:
    source_key: str
    status: str
    sha256: Optional[str] = None
    canonical_session_id: Optional[str] = None
    hr_points: int = 0
    error_detail: Optional[str] = None
    replaced_session_id: Optional[str] = None


class FitStore:
    """SQLite store for parsed FIT workouts and ingest bookkeeping."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Create with 0600 before SQLite opens it (when new)
        if not self.path.exists():
            fd = os.open(self.path, os.O_CREAT | os.O_RDWR, DB_MODE)
            os.close(fd)
        self.db = sqlite3.connect(str(self.path), isolation_level=None, timeout=30.0)
        self.db.row_factory = sqlite3.Row
        self._init_pragmas_and_schema()
        _chmod_db_files(self.path)

    def _init_pragmas_and_schema(self) -> None:
        self.db.execute("PRAGMA busy_timeout = 5000")
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.execute("PRAGMA synchronous = NORMAL")
        app_id = self.db.execute("PRAGMA application_id").fetchone()[0]
        if app_id == 0:
            self.db.execute(f"PRAGMA application_id = {APPLICATION_ID}")
            self.db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        elif app_id != APPLICATION_ID:
            raise ValueError(
                f"unexpected SQLite application_id: 0x{app_id:08x} "
                f"(expected 0x{APPLICATION_ID:08x})"
            )
        self.db.executescript(SCHEMA_SQL)
        # executescript commits implicitly; ensure foreign_keys remains ON
        self.db.execute("PRAGMA foreign_keys = ON")
        self._migrate_sessions_columns()

    def _migrate_sessions_columns(self) -> None:
        existing = {
            row[1] for row in self.db.execute("PRAGMA table_info(sessions)").fetchall()
        }
        for col, col_type in (
            ("hr_zone_ms_json", "TEXT"),
            ("anaerobic_te", "REAL"),
            ("avg_speed_mps", "REAL"),
            ("max_speed_mps", "REAL"),
            ("total_ascent_m", "INTEGER"),
            ("total_descent_m", "INTEGER"),
            ("avg_alt_m", "REAL"),
            ("max_alt_m", "REAL"),
            ("min_alt_m", "REAL"),
        ):
            if col not in existing:
                self.db.execute(f"ALTER TABLE sessions ADD COLUMN {col} {col_type}")

    def close(self) -> None:
        try:
            self.db.close()
        finally:
            _chmod_db_files(self.path)

    def __enter__(self) -> "FitStore":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def should_skip(
        self,
        source_key: str,
        size_bytes: int,
        remote_mtime: Optional[str],
    ) -> bool:
        """Return True if ``source_key`` was already processed with identical size and mtime."""
        row = self.db.execute(
            "SELECT size_bytes, remote_mtime FROM ingest_files WHERE source_key = ?",
            (source_key,),
        ).fetchone()
        if row is None:
            return False
        return row["size_bytes"] == int(size_bytes) and row["remote_mtime"] == remote_mtime

    def _upsert_ingest_row(
        self,
        *,
        source_key: str,
        source: str,
        remote_id: Optional[str],
        filename: str,
        size_bytes: int,
        remote_mtime: Optional[str],
        sha256: Optional[str],
        status: str,
        error_detail: Optional[str],
        canonical_session_id: Optional[str],
        now: str,
    ) -> None:
        if status not in VALID_STATUSES:
            raise ValueError(f"invalid ingest status: {status!r}")
        self.db.execute(
            """
            INSERT INTO ingest_files (
                source_key, source, remote_id, filename, size_bytes, remote_mtime,
                sha256, status, error_detail, canonical_session_id,
                first_seen_utc, processed_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_key) DO UPDATE SET
                source = excluded.source,
                remote_id = excluded.remote_id,
                filename = excluded.filename,
                size_bytes = excluded.size_bytes,
                remote_mtime = excluded.remote_mtime,
                sha256 = excluded.sha256,
                status = excluded.status,
                error_detail = excluded.error_detail,
                canonical_session_id = excluded.canonical_session_id,
                processed_utc = excluded.processed_utc
            """,
            (
                source_key,
                source,
                remote_id,
                filename,
                int(size_bytes),
                remote_mtime,
                sha256,
                status,
                error_detail,
                canonical_session_id,
                now,
                now,
            ),
        )

    def _insert_session(
        self,
        *,
        session_id: str,
        source: str,
        filename: str,
        raw_size: int,
        workout: FitWorkout,
        now: str,
    ) -> None:
        hr_zone_ms_json = json.dumps(workout.hr_zone_ms) if workout.hr_zone_ms is not None else None
        self.db.execute(
            """
            INSERT INTO sessions (
                session_id, source, manufacturer, product, filename,
                start_utc, start_ms, dur_s, sport, sub_sport,
                total_calories, distance_m, avg_hr, max_hr, min_hr,
                hr_points, training_effect, raw_size, imported_at,
                hr_zone_ms_json, anaerobic_te,
                avg_speed_mps, max_speed_mps,
                total_ascent_m, total_descent_m,
                avg_alt_m, max_alt_m, min_alt_m
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                session_id,
                source,
                workout.manufacturer,
                workout.product,
                filename,
                workout.start_utc,
                workout.start_ms,
                workout.dur_s,
                workout.sport,
                workout.sub_sport,
                workout.total_calories,
                workout.distance_m,
                workout.avg_hr,
                workout.max_hr,
                workout.min_hr,
                workout.hr_points,
                workout.training_effect,
                int(raw_size),
                now,
                hr_zone_ms_json,
                workout.anaerobic_te,
                workout.avg_speed_mps,
                workout.max_speed_mps,
                workout.total_ascent_m,
                workout.total_descent_m,
                workout.avg_alt_m,
                workout.max_alt_m,
                workout.min_alt_m,
            ),
        )
        if workout.hr_samples:
            self.db.executemany(
                "INSERT INTO hr_samples (session_id, ts_ms, hr) VALUES (?, ?, ?)",
                ((session_id, ts_ms, hr) for ts_ms, hr in workout.hr_samples),
            )

    def _find_duplicate_session(self, workout: FitWorkout) -> Optional[sqlite3.Row]:
        if workout.start_ms is None or workout.dur_s is None:
            return None
        return self.db.execute(
            """
            SELECT session_id, hr_points
            FROM sessions
            WHERE sport IS ?
              AND start_ms IS NOT NULL
              AND dur_s IS NOT NULL
              AND ABS(start_ms - ?) <= ?
              AND ABS(dur_s - ?) <= ?
            ORDER BY hr_points DESC
            LIMIT 1
            """,
            (
                workout.sport,
                workout.start_ms,
                DUP_START_TOLERANCE_MS,
                workout.dur_s,
                DUP_DUR_TOLERANCE_S,
            ),
        ).fetchone()

    def record_empty(
        self,
        *,
        source_key: str,
        source: str,
        remote_id: Optional[str],
        filename: str,
        remote_mtime: Optional[str] = None,
    ) -> IngestResult:
        now = _utc_now()
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self._upsert_ingest_row(
                source_key=source_key,
                source=source,
                remote_id=remote_id,
                filename=filename,
                size_bytes=0,
                remote_mtime=remote_mtime,
                sha256=None,
                status="empty",
                error_detail="0 bytes",
                canonical_session_id=None,
                now=now,
            )
            self.db.execute("COMMIT")
        except Exception:
            self.db.execute("ROLLBACK")
            raise
        return IngestResult(source_key=source_key, status="empty", error_detail="0 bytes")

    def record_error(
        self,
        *,
        source_key: str,
        source: str,
        remote_id: Optional[str],
        filename: str,
        size_bytes: int,
        error_detail: str,
        remote_mtime: Optional[str] = None,
        sha256: Optional[str] = None,
    ) -> IngestResult:
        now = _utc_now()
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self._upsert_ingest_row(
                source_key=source_key,
                source=source,
                remote_id=remote_id,
                filename=filename,
                size_bytes=size_bytes,
                remote_mtime=remote_mtime,
                sha256=sha256,
                status="error",
                error_detail=error_detail,
                canonical_session_id=None,
                now=now,
            )
            self.db.execute("COMMIT")
        except Exception:
            self.db.execute("ROLLBACK")
            raise
        return IngestResult(
            source_key=source_key,
            status="error",
            sha256=sha256,
            error_detail=error_detail,
        )

    def ingest_bytes(
        self,
        *,
        source_key: str,
        source: str,
        remote_id: Optional[str],
        filename: str,
        data: bytes,
        remote_mtime: Optional[str] = None,
    ) -> IngestResult:
        """Parse and ingest one FIT file atomically inside a single transaction."""
        size_bytes = len(data)
        if size_bytes == 0:
            return self.record_empty(
                source_key=source_key,
                source=source,
                remote_id=remote_id,
                filename=filename,
                remote_mtime=remote_mtime,
            )

        sha256 = hashlib.sha256(data).hexdigest()
        now = _utc_now()

        try:
            workout = parse_fit(data)
        except FitParseError as exc:
            detail = str(exc)
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self._upsert_ingest_row(
                    source_key=source_key,
                    source=source,
                    remote_id=remote_id,
                    filename=filename,
                    size_bytes=size_bytes,
                    remote_mtime=remote_mtime,
                    sha256=sha256,
                    status="corrupt",
                    error_detail=detail,
                    canonical_session_id=None,
                    now=now,
                )
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                raise
            return IngestResult(
                source_key=source_key,
                status="corrupt",
                sha256=sha256,
                error_detail=detail,
            )

        self.db.execute("BEGIN IMMEDIATE")
        try:
            existing_same_hash = self.db.execute(
                "SELECT session_id FROM sessions WHERE session_id = ?",
                (sha256,),
            ).fetchone()
            if existing_same_hash is not None:
                self._upsert_ingest_row(
                    source_key=source_key,
                    source=source,
                    remote_id=remote_id,
                    filename=filename,
                    size_bytes=size_bytes,
                    remote_mtime=remote_mtime,
                    sha256=sha256,
                    status="duplicate_content",
                    error_detail=None,
                    canonical_session_id=sha256,
                    now=now,
                )
                self.db.execute("COMMIT")
                return IngestResult(
                    source_key=source_key,
                    status="duplicate_content",
                    sha256=sha256,
                    canonical_session_id=sha256,
                    hr_points=workout.hr_points,
                )

            dup = self._find_duplicate_session(workout)
            replaced_sid: Optional[str] = None
            if dup is not None:
                existing_sid = dup["session_id"]
                existing_hr_points = int(dup["hr_points"])
                if workout.hr_points > existing_hr_points:
                    # Replace the poorer session with the richer one
                    self._insert_session(
                        session_id=sha256,
                        source=source,
                        filename=filename,
                        raw_size=size_bytes,
                        workout=workout,
                        now=now,
                    )
                    self.db.execute(
                        """
                        UPDATE ingest_files
                        SET status = 'duplicate_session',
                            canonical_session_id = ?,
                            processed_utc = ?
                        WHERE canonical_session_id = ? AND source_key != ?
                        """,
                        (sha256, now, existing_sid, source_key),
                    )
                    # Delete cascades to hr_samples
                    self.db.execute("DELETE FROM sessions WHERE session_id = ?", (existing_sid,))
                    replaced_sid = existing_sid
                else:
                    self._upsert_ingest_row(
                        source_key=source_key,
                        source=source,
                        remote_id=remote_id,
                        filename=filename,
                        size_bytes=size_bytes,
                        remote_mtime=remote_mtime,
                        sha256=sha256,
                        status="duplicate_session",
                        error_detail=f"matches session {existing_sid[:12]} (hr_points {existing_hr_points} >= {workout.hr_points})",
                        canonical_session_id=existing_sid,
                        now=now,
                    )
                    self.db.execute("COMMIT")
                    return IngestResult(
                        source_key=source_key,
                        status="duplicate_session",
                        sha256=sha256,
                        canonical_session_id=existing_sid,
                        hr_points=workout.hr_points,
                    )
            else:
                self._insert_session(
                    session_id=sha256,
                    source=source,
                    filename=filename,
                    raw_size=size_bytes,
                    workout=workout,
                    now=now,
                )

            self._upsert_ingest_row(
                source_key=source_key,
                source=source,
                remote_id=remote_id,
                filename=filename,
                size_bytes=size_bytes,
                remote_mtime=remote_mtime,
                sha256=sha256,
                status="ok",
                error_detail=None,
                canonical_session_id=sha256,
                now=now,
            )
            self.db.execute("COMMIT")
            return IngestResult(
                source_key=source_key,
                status="ok",
                sha256=sha256,
                canonical_session_id=sha256,
                hr_points=workout.hr_points,
                replaced_session_id=replaced_sid,
            )
        except Exception:
            self.db.execute("ROLLBACK")
            raise

    def stats(self) -> dict:
        """Return summary counts for status reporting."""
        sessions_count = self.db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        hr_count = self.db.execute("SELECT COUNT(*) FROM hr_samples").fetchone()[0]
        by_status = {
            row[0]: row[1]
            for row in self.db.execute(
                "SELECT status, COUNT(*) FROM ingest_files GROUP BY status ORDER BY status"
            ).fetchall()
        }
        return {
            "sessions": sessions_count,
            "hr_samples": hr_count,
            "ingest_files": sum(by_status.values()),
            "by_status": by_status,
        }


def backup_db(src_path: str | Path, dst_path: str | Path) -> dict:
    """Create an atomic online SQLite backup with ``0600`` permissions."""
    src = Path(src_path)
    dst = Path(dst_path)
    if not src.exists():
        raise FileNotFoundError(f"source database does not exist: {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)

    fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.", suffix=".tmp", dir=str(dst.parent))
    tmp_path = Path(tmp_name)
    try:
        os.close(fd)
        os.chmod(tmp_path, DB_MODE)
        with sqlite3.connect(f"file:{src}?mode=ro", uri=True) as src_conn:
            with sqlite3.connect(str(tmp_path)) as dst_conn:
                src_conn.backup(dst_conn)
        os.chmod(tmp_path, DB_MODE)
        os.replace(tmp_path, dst)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    _chmod_0600(dst)
    return verify_db(dst)


def verify_db(db_path: str | Path) -> dict:
    """Verify integrity, application_id, foreign keys, schema, and row counts."""
    path = Path(db_path)
    if not path.exists():
        return {"ok": False, "error": f"missing database: {path}"}
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        conn.execute("PRAGMA busy_timeout = 5000")
        try:
            app_id = conn.execute("PRAGMA application_id").fetchone()[0]
            if app_id != APPLICATION_ID:
                return {
                    "ok": False,
                    "error": f"unexpected application_id: 0x{app_id:08x} (expected 0x{APPLICATION_ID:08x})",
                }
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            missing = sorted(REQUIRED_TABLES - tables)
            if missing:
                return {"ok": False, "error": f"missing tables: {', '.join(missing)}"}
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
            if integrity != "ok":
                return {"ok": False, "error": f"integrity_check failed: {integrity}"}
            fk_errors = conn.execute("PRAGMA foreign_key_check").fetchall()
            if fk_errors:
                return {"ok": False, "error": f"foreign_key_check failed: {len(fk_errors)} issues"}
            sessions_count = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
            hr_count = conn.execute("SELECT COUNT(*) FROM hr_samples").fetchone()[0]
            ingest_count = conn.execute("SELECT COUNT(*) FROM ingest_files").fetchone()[0]
            journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            return {
                "ok": True,
                "path": str(path),
                "application_id": f"0x{app_id:08x}",
                "journal_mode": journal_mode,
                "sessions": sessions_count,
                "hr_samples": hr_count,
                "ingest_files": ingest_count,
            }
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        return {"ok": False, 
"error": str(exc)}
