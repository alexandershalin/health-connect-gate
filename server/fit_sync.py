#!/usr/bin/env python3
"""Autonomous opt-in CLI for syncing FIT workout files into fit_workouts.sqlite3.

Commands:
  sync         Incrementally sync FIT files (no-op when HEALTH_FIT_ENABLED=0).
  status       Read-only summary of configuration and FIT database counts.
  verify       Read-only integrity check of fit_workouts.sqlite3.
  backup       Atomic online SQLite backup (mode 0600).
  auth-gdrive  Run one-time OAuth2 PKCE flow with drive.readonly scope.

Stdlib only. Does not modify receiver.py or health_sync.sqlite3.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import sqlite3
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Mapping, Optional

SERVER_DIR = Path(__file__).resolve().parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from fit_sources import FitSource  # noqa: E402
from fit_sqlite import FitStore, backup_db, verify_db  # noqa: E402

_TRUTHY = {"1", "true", "yes", "on"}
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_ARCHIVE_MODE = 0o600


@dataclass(frozen=True)
class FitConfig:
    enabled: bool
    root_dir: Path
    db_path: Path
    lock_path: Path
    source: str
    local_dir: Optional[str]
    archive_dir: Optional[str]
    gdrive_folder_id: Optional[str]
    gdrive_credentials: Optional[str]
    gdrive_token: Optional[str]


def load_config(env: Optional[Mapping[str, str]] = None) -> FitConfig:
    src = os.environ if env is None else env
    enabled = (src.get("HEALTH_FIT_ENABLED") or "0").strip().lower() in _TRUTHY
    root_raw = (src.get("HEALTH_FIT_ROOT") or src.get("HEALTH_RECEIVER_ROOT") or "./data").strip()
    root_dir = Path(root_raw).expanduser()
    db_raw = (src.get("HEALTH_FIT_DB") or "").strip()
    db_path = Path(db_raw).expanduser() if db_raw else root_dir / "fit_workouts.sqlite3"
    lock_raw = (src.get("HEALTH_FIT_LOCK") or "").strip()
    lock_path = Path(lock_raw).expanduser() if lock_raw else SERVER_DIR / "run" / "fit_sync.lock"
    source = (src.get("HEALTH_FIT_SOURCE") or "local").strip().lower()
    return FitConfig(
        enabled=enabled,
        root_dir=root_dir,
        db_path=db_path,
        lock_path=lock_path,
        source=source,
        local_dir=(src.get("HEALTH_FIT_LOCAL_DIR") or "").strip() or None,
        archive_dir=(src.get("HEALTH_FIT_ARCHIVE_DIR") or "").strip() or None,
        gdrive_folder_id=(src.get("HEALTH_FIT_GDRIVE_FOLDER_ID") or "").strip() or None,
        gdrive_credentials=(src.get("HEALTH_FIT_GDRIVE_CREDENTIALS") or "").strip() or None,
        gdrive_token=(src.get("HEALTH_FIT_GDRIVE_TOKEN") or "").strip() or None,
    )


def _safe_filename(name: str) -> str:
    base = Path(name).name
    cleaned = _SAFE_NAME_RE.sub("_", base).strip("._") or "workout.fit"
    if not cleaned.lower().endswith(".fit"):
        cleaned = f"{cleaned}.fit"
    return cleaned


def _archive_fit_bytes(archive_dir: str | Path, sha256: str, filename: str, data: bytes) -> Path:
    now = datetime.now(timezone.utc)
    subdir = Path(archive_dir).expanduser() / f"{now.year:04d}" / f"{now.month:02d}"
    subdir.mkdir(parents=True, exist_ok=True)
    dst = subdir / f"{sha256[:8]}_{_safe_filename(filename)}"
    if not dst.exists():
        dst.write_bytes(data)
        try:
            os.chmod(dst, _ARCHIVE_MODE)
        except OSError:
            pass
    return dst


@contextlib.contextmanager
def acquire_lock(lock_path: Path) -> Iterator[None]:
    """Acquire an exclusive non-blocking flock; raises BlockingIOError if busy."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)


def build_source(cfg: FitConfig) -> FitSource:
    """Instantiate the configured FitSource with lazy import for gdrive."""
    if cfg.source == "local":
        if not cfg.local_dir:
            raise ValueError("HEALTH_FIT_LOCAL_DIR is required when HEALTH_FIT_SOURCE=local")
        from fit_sources.local import LocalFitSource

        return LocalFitSource(cfg.local_dir)
    if cfg.source == "gdrive":
        if not cfg.gdrive_folder_id:
            raise ValueError("HEALTH_FIT_GDRIVE_FOLDER_ID is required when HEALTH_FIT_SOURCE=gdrive")
        if not cfg.gdrive_credentials:
            raise ValueError("HEALTH_FIT_GDRIVE_CREDENTIALS is required when HEALTH_FIT_SOURCE=gdrive")
        if not cfg.gdrive_token:
            raise ValueError("HEALTH_FIT_GDRIVE_TOKEN is required when HEALTH_FIT_SOURCE=gdrive")
        from fit_sources.gdrive import GDriveFitSource

        return GDriveFitSource(
            folder_id=cfg.gdrive_folder_id,
            credentials_path=cfg.gdrive_credentials,
            token_path=cfg.gdrive_token,
        )
    raise ValueError(f"unsupported HEALTH_FIT_SOURCE: {cfg.source!r} (expected 'local' or 'gdrive')")


def sync_from_source(
    store: FitStore,
    source: FitSource,
    *,
    archive_dir: Optional[str | Path] = None,
) -> dict:
    """Incrementally sync FIT items from ``source`` into ``store`` (1 file = 1 tx)."""
    summary = {
        "source": source.source_name,
        "scanned": 0,
        "skipped": 0,
        "ok": 0,
        "empty": 0,
        "corrupt": 0,
        "duplicate_content": 0,
        "duplicate_session": 0,
        "errors": 0,
    }
    items = source.list_items()
    summary["scanned"] = len(items)
    for item in items:
        if store.should_skip(item.source_key, item.size_bytes, item.remote_mtime):
            summary["skipped"] += 1
            continue
        if item.size_bytes == 0:
            store.record_empty(
                source_key=item.source_key,
                source=item.source,
                remote_id=item.remote_id,
                filename=item.filename,
                remote_mtime=item.remote_mtime,
            )
            summary["empty"] += 1
            continue
        try:
            data = source.fetch_bytes(item)
            res = store.ingest_bytes(
                source_key=item.source_key,
                source=item.source,
                remote_id=item.remote_id,
                filename=item.filename,
                data=data,
                remote_mtime=item.remote_mtime,
            )
            if archive_dir and res.sha256:
                _archive_fit_bytes(archive_dir, res.sha256, item.filename, data)
            if res.status in summary:
                summary[res.status] += 1
            else:
                summary["errors"] += 1
        except Exception as exc:
            store.record_error(
                source_key=item.source_key,
                source=item.source,
                remote_id=item.remote_id,
                filename=item.filename,
                size_bytes=item.size_bytes,
                error_detail=str(exc)[:500],
                remote_mtime=item.remote_mtime,
            )
            summary["errors"] += 1
    return summary


def _read_status(cfg: FitConfig) -> dict:
    info: dict = {
        "enabled": cfg.enabled,
        "source": cfg.source,
        "db_path": str(cfg.db_path),
        "db_exists": cfg.db_path.exists(),
    }
    if not cfg.db_path.exists():
        return info
    conn = sqlite3.connect(f"file:{cfg.db_path}?mode=ro", uri=True)
    conn.execute("PRAGMA busy_timeout = 5000")
    try:
        info["sessions"] = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        info["hr_samples"] = conn.execute("SELECT COUNT(*) FROM hr_samples").fetchone()[0]
        by_status = {
            row[0]: row[1]
            for row in conn.execute(
                "SELECT status, COUNT(*) FROM ingest_files GROUP BY status ORDER BY status"
            ).fetchall()
        }
        info["ingest_files"] = sum(by_status.values())
        info["by_status"] = by_status
    finally:
        conn.close()
    return info


def _emit(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))


def cmd_sync(cfg: FitConfig) -> int:
    if not cfg.enabled:
        _emit({"status": "disabled", "enabled": False})
        return 0
    try:
        source = build_source(cfg)
    except Exception as exc:
        _emit({"status": "error", "error": str(exc)})
        return 1
    try:
        with acquire_lock(cfg.lock_path):
            with FitStore(cfg.db_path) as store:
                summary = sync_from_source(store, source, archive_dir=cfg.archive_dir)
    except BlockingIOError:
        _emit({"status": "locked", "lock_path": str(cfg.lock_path)})
        return 0
    except Exception as exc:
        _emit({"status": "error", "error": str(exc)})
        return 1
    _emit({"status": "ok", **summary})
    return 0


def cmd_status(cfg: FitConfig) -> int:
    try:
        _emit(_read_status(cfg))
        return 0
    except sqlite3.DatabaseError as exc:
        _emit({"ok": False, "error": str(exc)})
        return 1


def cmd_verify(cfg: FitConfig, target: Optional[str]) -> int:
    db_path = Path(target).expanduser() if target else cfg.db_path
    result = verify_db(db_path)
    _emit(result)
    return 0 if result.get("ok") else 1


def cmd_backup(cfg: FitConfig, dst: str) -> int:
    try:
        result = backup_db(cfg.db_path, Path(dst).expanduser())
        _emit(result)
        return 0 if result.get("ok") else 1
    except Exception as exc:
        _emit({"ok": False, "error": str(exc)})
        return 1


def cmd_auth_gdrive(cfg: FitConfig, port: int, timeout: int) -> int:
    if not cfg.gdrive_credentials:
        _emit({"ok": False, "error": "HEALTH_FIT_GDRIVE_CREDENTIALS is required"})
        return 1
    if not cfg.gdrive_token:
        _emit({"ok": False, "error": "HEALTH_FIT_GDRIVE_TOKEN is required"})
        return 1
    from fit_sources.gdrive import run_oauth_pkce

    try:
        out = run_oauth_pkce(
            credentials_path=cfg.gdrive_credentials,
            token_path=cfg.gdrive_token,
            port=port,
            timeout=timeout,
        )
        _emit({"ok": True, "token_path": str(out)})
        return 0
    except Exception as exc:
        _emit({"ok": False, "error": str(exc)})
        return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Opt-in FIT workout sync CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("sync", help="Incrementally sync FIT files (no-op when disabled)")
    sub.add_parser("status", help="Show read-only FIT sync status")

    p_verify = sub.add_parser("verify", help="Verify FIT SQLite database integrity (read-only)")
    p_verify.add_argument("file", nargs="?", help="Path to SQLite file (default: HEALTH_FIT_DB)")

    p_backup = sub.add_parser("backup", help="Create atomic online backup (mode 0600)")
    p_backup.add_argument("destination", help="Destination SQLite file path")

    p_auth = sub.add_parser("auth-gdrive", help="Authorize Google Drive read-only access (OAuth2 PKCE)")
    p_auth.add_argument("--port", type=int, default=0, help="Local callback port (0 = auto)")
    p_auth.add_argument("--timeout", type=int, default=300, help="Callback wait timeout in seconds")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    cfg = load_config()
    if args.command == "sync":
        return cmd_sync(cfg)
    if args.command == "status":
        return cmd_status(cfg)
    if args.command == "verify":
        return cmd_verify(cfg, args.file)
    if args.command == "backup":
        return cmd_backup(cfg, args.destination)
    if args.command == "auth-gdrive":
        return cmd_auth_gdrive(cfg, args.port, args.timeout)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
