"""Unit tests for fit_sync CLI and fit_sources (local + gdrive, all mocked/synthetic).

Run:  python3 -m unittest tests.test_fit_sync -v
"""
from __future__ import annotations

import fcntl
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest import mock

SERVER_DIR = Path(__file__).resolve().parent.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import fit_sync  # noqa: E402
from fit_sources import FitItem  # noqa: E402
from fit_sources.local import LocalFitSource  # noqa: E402
from fit_sqlite import FitStore  # noqa: E402
from tests.test_fit_parser import build_synthetic_fit  # noqa: E402

FIT_SYNC_SCRIPT = SERVER_DIR / "fit_sync.py"


def _run_cli(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("HEALTH_FIT_") and k != "HEALTH_RECEIVER_ROOT"
    }
    clean_env.update(env)
    return subprocess.run(
        [sys.executable, str(FIT_SYNC_SCRIPT), *args],
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
    )


class TestOptInAndLazyImport(unittest.TestCase):
    def test_disabled_by_default_creates_no_db_or_lock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path = root / "fit_workouts.sqlite3"
            lock_path = root / "run" / "fit_sync.lock"
            proc = _run_cli(
                ["sync"],
                {
                    "HEALTH_FIT_ENABLED": "0",
                    "HEALTH_FIT_DB": str(db_path),
                    "HEALTH_FIT_LOCK": str(lock_path),
                },
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["status"], "disabled")
            self.assertFalse(payload["enabled"])
            self.assertFalse(db_path.exists())
            self.assertFalse(lock_path.exists())
            self.assertFalse((root / "run").exists())

    def test_unset_enabled_is_disabled_and_no_db(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path = root / "fit_workouts.sqlite3"
            lock_path = root / "fit_sync.lock"
            proc = _run_cli(
                ["sync"],
                {
                    "HEALTH_FIT_DB": str(db_path),
                    "HEALTH_FIT_LOCK": str(lock_path),
                },
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(proc.stdout)["status"], "disabled")
            self.assertFalse(db_path.exists())
            self.assertFalse(lock_path.exists())

    def test_local_sync_does_not_import_gdrive(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            local_dir = root / "fits"
            local_dir.mkdir()
            (local_dir / "a.fit").write_bytes(build_synthetic_fit(hr_values=[120, 125]))
            code = (
                "import sys; sys.path.insert(0, %r); "
                "import fit_sync; "
                "rc = fit_sync.main(['sync']); "
                "assert rc == 0; "
                "assert 'fit_sources.gdrive' not in sys.modules, 'gdrive eagerly imported'"
                % str(SERVER_DIR)
            )
            env = dict(os.environ)
            env.update({
                "HEALTH_FIT_ENABLED": "1",
                "HEALTH_FIT_SOURCE": "local",
                "HEALTH_FIT_LOCAL_DIR": str(local_dir),
                "HEALTH_FIT_DB": str(root / "fit.sqlite3"),
                "HEALTH_FIT_LOCK": str(root / "fit.lock"),
            })
            proc = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


class TestLocalSourceAndSync(unittest.TestCase):
    def test_local_sync_incremental_dedup_archive_and_cli(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            local_dir = root / "incoming"
            nested = local_dir / "z_2026" / "sub"
            nested.mkdir(parents=True)
            archive_dir = root / "archive"
            db_path = root / "fit_workouts.sqlite3"
            lock_path = root / "fit_sync.lock"
            backup_path = root / "backup.sqlite3"

            fit_rich = build_synthetic_fit(start_ts_fit=1_100_000_000, hr_values=[130, 135, 140])
            fit_poor = build_synthetic_fit(start_ts_fit=1_100_000_000, hr_values=[130])
            fit_corrupt = b"not-a-fit-file" * 4

            (local_dir / "a_rich.fit").write_bytes(fit_rich)
            (local_dir / "b_dup_content.FIT").write_bytes(fit_rich)
            (nested / "c_dup_session.fit").write_bytes(fit_poor)
            (local_dir / "d_empty.fit").write_bytes(b"")
            (local_dir / "e_corrupt.fit").write_bytes(fit_corrupt)
            (local_dir / "notes.txt").write_text("ignore me", encoding="utf-8")

            env = {
                "HEALTH_FIT_ENABLED": "1",
                "HEALTH_FIT_SOURCE": "local",
                "HEALTH_FIT_LOCAL_DIR": str(local_dir),
                "HEALTH_FIT_ARCHIVE_DIR": str(archive_dir),
                "HEALTH_FIT_DB": str(db_path),
                "HEALTH_FIT_LOCK": str(lock_path),
            }

            # First sync
            p1 = _run_cli(["sync"], env)
            self.assertEqual(p1.returncode, 0, p1.stderr)
            s1 = json.loads(p1.stdout)
            self.assertEqual(s1["status"], "ok")
            self.assertEqual(s1["scanned"], 5)
            self.assertEqual(s1["ok"], 1)
            self.assertEqual(s1["duplicate_content"], 1)
            self.assertEqual(s1["duplicate_session"], 1)
            self.assertEqual(s1["empty"], 1)
            self.assertEqual(s1["corrupt"], 1)
            self.assertEqual(s1["errors"], 0)

            # Archive files created with 0600
            archived = list(archive_dir.rglob("*.fit"))
            self.assertGreaterEqual(len(archived), 2)
            for af in archived:
                self.assertEqual(stat.S_IMODE(af.stat().st_mode), 0o600)

            # Second sync skips all unchanged files
            p2 = _run_cli(["sync"], env)
            self.assertEqual(p2.returncode, 0, p2.stderr)
            s2 = json.loads(p2.stdout)
            self.assertEqual(s2["scanned"], 5)
            self.assertEqual(s2["skipped"], 5)
            self.assertEqual(s2["ok"], 0)

            # status
            ps = _run_cli(["status"], env)
            self.assertEqual(ps.returncode, 0, ps.stderr)
            st = json.loads(ps.stdout)
            self.assertTrue(st["db_exists"])
            self.assertEqual(st["sessions"], 1)
            self.assertEqual(st["hr_samples"], 3)
            self.assertEqual(st["ingest_files"], 5)

            # verify
            pv = _run_cli(["verify"], env)
            self.assertEqual(pv.returncode, 0, pv.stderr)
            self.assertTrue(json.loads(pv.stdout)["ok"])

            # backup + verify backup
            pb = _run_cli(["backup", str(backup_path)], env)
            self.assertEqual(pb.returncode, 0, pb.stderr)
            self.assertTrue(backup_path.exists())
            self.assertEqual(stat.S_IMODE(backup_path.stat().st_mode), 0o600)
            pvb = _run_cli(["verify", str(backup_path)], env)
            self.assertEqual(pvb.returncode, 0, pvb.stderr)
            self.assertTrue(json.loads(pvb.stdout)["ok"])

    def test_status_without_db_is_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "missing.sqlite3"
            proc = _run_cli(["status"], {"HEALTH_FIT_DB": str(db_path)})
            self.assertEqual(proc.returncode, 0, proc.stderr)
            info = json.loads(proc.stdout)
            self.assertFalse(info["db_exists"])
            self.assertFalse(db_path.exists())

    def test_lock_contention_returns_locked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            local_dir = root / "fits"
            local_dir.mkdir()
            lock_path = root / "fit.lock"
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                proc = _run_cli(
                    ["sync"],
                    {
                        "HEALTH_FIT_ENABLED": "1",
                        "HEALTH_FIT_SOURCE": "local",
                        "HEALTH_FIT_LOCAL_DIR": str(local_dir),
                        "HEALTH_FIT_DB": str(root / "fit.sqlite3"),
                        "HEALTH_FIT_LOCK": str(lock_path),
                    },
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(json.loads(proc.stdout)["status"], "locked")
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)

    def test_local_source_blocks_path_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = LocalFitSource(root / "fits")
            item = FitItem(
                source_key="local:../secret.fit",
                source="local",
                remote_id="../secret.fit",
                filename="secret.fit",
                size_bytes=10,
            )
            with self.assertRaises(ValueError):
                src.fetch_bytes(item)

    def test_fetch_error_is_recorded_and_sync_continues(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            good_bytes = build_synthetic_fit(hr_values=[110, 115])

            class _FlakySource:
                source_name = "local"

                def list_items(self) -> list[FitItem]:
                    return [
                        FitItem("local:bad.fit", "local", "bad.fit", "bad.fit", 100, "2026-12-01T00:00:00Z"),
                        FitItem("local:good.fit", "local", "good.fit", "good.fit", len(good_bytes), "2026-12-01T00:00:00Z"),
                    ]

                def fetch_bytes(self, item: FitItem) -> bytes:
                    if item.remote_id == "bad.fit":
                        raise OSError("simulated read error")
                    return good_bytes

            with FitStore(root / "fit.sqlite3") as store:
                summary = fit_sync.sync_from_source(store, _FlakySource())
                self.assertEqual(summary["scanned"], 2)
                self.assertEqual(summary["errors"], 1)
                self.assertEqual(summary["ok"], 1)


class TestGDriveSource(unittest.TestCase):
    def test_auth_url_uses_drive_readonly_and_pkce(self) -> None:
        from fit_sources import gdrive

        url = gdrive.build_auth_url(
            client_id="cid-123",
            redirect_uri="http://127.0.0.1:8080/callback",
            state="st-xyz",
            code_challenge="chal-abc",
        )
        parsed = urllib.parse.urlparse(url)
        qs = urllib.parse.parse_qs(parsed.query)
        self.assertEqual(qs["scope"], ["https://www.googleapis.com/auth/drive.readonly"])
        self.assertEqual(qs["code_challenge_method"], ["S256"])
        self.assertEqual(qs["access_type"], ["offline"])
        self.assertEqual(qs["prompt"], ["consent"])

    def test_refresh_list_pagination_and_fetch(self) -> None:
        from fit_sources import gdrive

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            creds = root / "client_secret.json"
            token = root / "token.json"
            creds.write_text(
                json.dumps({
                    "installed": {
                        "client_id": "test-cid",
                        "client_secret": "GOCSPX-fake",
                        "token_uri": "https://oauth2.googleapis.com/token",
                    }
                }),
                encoding="utf-8",
            )
            token.write_text(
                json.dumps({
                    "access_token": "expired",
                    "refresh_token": "ref-tok",
                    "expires_at": 100,
                }),
                encoding="utf-8",
            )

            calls: list[tuple[str, str, str | None]] = []
            fake_bytes = build_synthetic_fit(hr_values=[140])

            def fake_opener(req, timeout):
                url = req.full_url
                auth = req.headers.get("Authorization")
                calls.append((req.get_method(), url, auth))
                if url == "https://oauth2.googleapis.com/token":
                    return json.dumps({"access_token": "ya29.fresh", "expires_in": 3600}).encode()
                if "pageToken=p2" in url:
                    return json.dumps({
                        "files": [
                            {"id": "f2", "name": "two.FIT", "size": "200", "modifiedTime": "2026-12-02T00:00:00Z"},
                            {"id": "f3", "name": "readme.md", "size": "50"},
                        ]
                    }).encode()
                if "/files?" in url:
                    return json.dumps({
                        "files": [
                            {"id": "f1", "name": "one.fit", "size": "100", "modifiedTime": "2026-12-01T00:00:00Z"},
                        ],
                        "nextPageToken": "p2",
                    }).encode()
                if "/files/f1?" in url:
                    return fake_bytes
                raise AssertionError(f"unexpected request: {url}")

            client = gdrive.GoogleDriveClient(
                credentials_path=creds,
                token_path=token,
                opener=fake_opener,
                clock=lambda: 1000.0,
            )
            src = gdrive.GDriveFitSource(
                folder_id="folder-abc",
                credentials_path=creds,
                token_path=token,
                client=client,
            )
            items = src.list_items()
            self.assertEqual([i.remote_id for i in items], ["f1", "f2"])
            self.assertEqual([i.source_key for i in items], ["gdrive:f1", "gdrive:f2"])
            self.assertEqual(src.fetch_bytes(items[0]), fake_bytes)

            # Token file refreshed and kept 0600
            self.assertEqual(stat.S_IMODE(token.stat().st_mode), 0o600)
            updated = json.loads(token.read_text(encoding="utf-8"))
            self.assertEqual(updated["access_token"], "ya29.fresh")
            self.assertEqual(updated["expires_at"], 4600.0)

            # Authorization header used Bearer fresh token
            drive_calls = [c for c in calls if "googleapis.com/drive" in c[1]]
            self.assertEqual(len(drive_calls), 3)
            for _, _, auth in drive_calls:
                self.assertEqual(auth, "Bearer ya29.fresh")

    def test_error_redaction_strips_secrets(self) -> None:
        from fit_sources import gdrive

        fake_access = "ya" + "29.secret_tok"
        fake_secret = "GOC" + "SPX-secret_val"
        req = mock.Mock()
        err = urllib.error.HTTPError(
            "https://oauth2.googleapis.com/token?access_token=abc",
            401,
            "Unauthorized",
            hdrs=None,
            fp=io.BytesIO(f"Bearer {fake_access} {fake_secret} refresh_token=xyz".encode()),
        )
        try:
            with mock.patch("urllib.request.urlopen", side_effect=err):
                with self.assertRaises(gdrive.GDriveError) as ctx:
                    gdrive._http_open(req, 5)
        finally:
            err.close()
        msg = str(ctx.exception)
        self.assertNotIn(fake_access, msg)
        self.assertNotIn(fake_secret, msg)
        self.assertNotIn("refresh_token=xyz", msg)
        self.assertIn("<redacted>", msg)

    def test_auth_gdrive_missing_env_fails_cleanly(self) -> None:
        proc = _run_cli(["auth-gdrive"], {})
        self.assertEqual(proc.returncode, 1)
        self.assertFalse(json.loads(proc.stdout)["ok"])


if __name__ == "__main__":
    unittest.main()
