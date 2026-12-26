"""Unit tests for fit_workouts.sqlite3 storage layer (all fixtures synthetic).

Run:  python3 -m unittest tests.test_fit_sqlite -v
"""
import os
import sqlite3
import stat
import sys
import tempfile
import unittest
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from fit_sqlite import APPLICATION_ID, FitStore, backup_db, verify_db  # noqa: E402
from tests.test_fit_parser import build_synthetic_fit  # noqa: E402


class TestFitSqlite(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "fit_workouts.sqlite3"
        self.backup_path = Path(self.tmpdir.name) / "backup.sqlite3"

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_schema_pragmas_and_permissions(self):
        with FitStore(self.db_path) as store:
            app_id = store.db.execute("PRAGMA application_id").fetchone()[0]
            journal = store.db.execute("PRAGMA journal_mode").fetchone()[0]
            self.assertEqual(app_id, APPLICATION_ID)
            self.assertEqual(app_id, 0x46495457)
            self.assertEqual(journal.lower(), "wal")

            tables = {
                r[0]
                for r in store.db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            self.assertTrue({"ingest_files", "sessions", "hr_samples"}.issubset(tables))

        if os.name == "posix":
            mode = stat.S_IMODE(self.db_path.stat().st_mode)
            self.assertEqual(mode, 0o600)

    def test_ingest_valid_and_idempotency(self):
        fit_data = build_synthetic_fit(hr_values=[120, 125, 130])
        with FitStore(self.db_path) as store:
            res = store.ingest_bytes(
                source_key="local:/tmp/w1.fit",
                source="local",
                remote_id=None,
                filename="w1.fit",
                data=fit_data,
                remote_mtime="2026-12-26T10:00:00Z",
            )
            self.assertEqual(res.status, "ok")
            self.assertEqual(res.hr_points, 3)
            self.assertTrue(store.should_skip("local:/tmp/w1.fit", len(fit_data), "2026-12-26T10:00:00Z"))
            self.assertFalse(store.should_skip("local:/tmp/w1.fit", len(fit_data) + 1, "2026-12-26T10:00:00Z"))
            self.assertFalse(store.should_skip("local:/tmp/w1.fit", len(fit_data), "2026-12-26T11:00:00Z"))

            st = store.stats()
            self.assertEqual(st["sessions"], 1)
            self.assertEqual(st["hr_samples"], 3)
            self.assertEqual(st["ingest_files"], 1)

    def test_empty_and_corrupt_files(self):
        bad_crc = build_synthetic_fit(hr_values=[120], corrupt_file_crc=True)
        with FitStore(self.db_path) as store:
            r_empty = store.ingest_bytes(
                source_key="local:empty.fit",
                source="local",
                remote_id=None,
                filename="Zepp20261027081248.fit",
                data=b"",
                remote_mtime="2026-12-26T10:00:00Z",
            )
            self.assertEqual(r_empty.status, "empty")
            self.assertTrue(store.should_skip("local:empty.fit", 0, "2026-12-26T10:00:00Z"))

            r_corrupt = store.ingest_bytes(
                source_key="local:corrupt.fit",
                source="local",
                remote_id=None,
                filename="bad.fit",
                data=bad_crc,
                remote_mtime="2026-12-26T10:00:00Z",
            )
            self.assertEqual(r_corrupt.status, "corrupt")
            self.assertIn("CRC", r_corrupt.error_detail or "")

            st = store.stats()
            self.assertEqual(st["sessions"], 0)
            self.assertEqual(st["hr_samples"], 0)
            self.assertEqual(st["by_status"], {"corrupt": 1, "empty": 1})

    def test_duplicate_content_same_sha256_different_name(self):
        fit_data = build_synthetic_fit(hr_values=[130, 135])
        with FitStore(self.db_path) as store:
            r1 = store.ingest_bytes(
                source_key="local:a.fit",
                source="local",
                remote_id=None,
                filename="Zepp20261024192228.fit",
                data=fit_data,
            )
            r2 = store.ingest_bytes(
                source_key="gdrive:file-2",
                source="gdrive",
                remote_id="file-2",
                filename="Zepp20261024192228 (1).fit",
                data=fit_data,
            )
            self.assertEqual(r1.status, "ok")
            self.assertEqual(r2.status, "duplicate_content")
            self.assertEqual(r2.canonical_session_id, r1.canonical_session_id)
            self.assertEqual(store.stats()["sessions"], 1)
            self.assertEqual(store.stats()["hr_samples"], 2)

    def test_duplicate_session_keeps_more_hr_points(self):
        # Same start_ms/sport/dur_s, different sha256 due to HR count
        fewer = build_synthetic_fit(hr_values=[120, 130])
        more = build_synthetic_fit(hr_values=[120, 130, 140, 150])
        with FitStore(self.db_path) as store:
            r1 = store.ingest_bytes(
                source_key="local:fewer.fit",
                source="local",
                remote_id=None,
                filename="fewer.fit",
                data=fewer,
            )
            self.assertEqual(r1.status, "ok")
            self.assertEqual(store.stats()["hr_samples"], 2)

            # Incoming has MORE HR points -> replaces previous session
            r2 = store.ingest_bytes(
                source_key="local:more.fit",
                source="local",
                remote_id=None,
                filename="more.fit",
                data=more,
            )
            self.assertEqual(r2.status, "ok")
            self.assertEqual(r2.replaced_session_id, r1.canonical_session_id)
            self.assertEqual(store.stats()["sessions"], 1)
            self.assertEqual(store.stats()["hr_samples"], 4)

            old_row = store.db.execute(
                "SELECT status, canonical_session_id FROM ingest_files WHERE source_key='local:fewer.fit'"
            ).fetchone()
            self.assertEqual(old_row["status"], "duplicate_session")
            self.assertEqual(old_row["canonical_session_id"], r2.canonical_session_id)

            # Incoming has FEWER HR points -> kept as duplicate_session
            fewer2 = build_synthetic_fit(hr_values=[125, 135, 145])
            r3 = store.ingest_bytes(
                source_key="local:fewer2.fit",
                source="local",
                remote_id=None,
                filename="fewer2.fit",
                data=fewer2,
            )
            self.assertEqual(r3.status, "duplicate_session")
            self.assertEqual(r3.canonical_session_id, r2.canonical_session_id)
            self.assertEqual(store.stats()["sessions"], 1)
            self.assertEqual(store.stats()["hr_samples"], 4)

    def test_backup_and_verify(self):
        fit_data = build_synthetic_fit(hr_values=[115, 125, 135])
        with FitStore(self.db_path) as store:
            store.ingest_bytes(
                source_key="local:w1.fit",
                source="local",
                remote_id=None,
                filename="w1.fit",
                data=fit_data,
            )

        info = backup_db(self.db_path, self.backup_path)
        self.assertTrue(info["ok"], info)
        self.assertEqual(info["application_id"], "0x46495457")
        self.assertEqual(info["sessions"], 1)
        self.assertEqual(info["hr_samples"], 3)
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(self.backup_path.stat().st_mode), 0o600)

        # Wrong application_id fails verify
        wrong_db = Path(self.tmpdir.name) / "wrong.sqlite3"
        with sqlite3.connect(str(wrong_db)) as conn:
            conn.execute("CREATE TABLE t (id INTEGER)")
        bad = verify_db(wrong_db)
        self.assertFalse(bad["ok"])
        self.assertIn("application_id", bad["error"])

    def test_wrong_application_id_rejected_on_open(self):
        wrong_db = Path(self.tmpdir.name) / "foreign.sqlite3"
        with sqlite3.connect(str(wrong_db)) as conn:
            conn.execute("PRAGMA application_id = 0x12345678")
        with self.assertRaises(ValueError):
            FitStore(wrong_db)

    def test_extended_session_fields_stored(self):
        fit_data = build_synthetic_fit(
            hr_values=[120, 135],
            anaerobic_te_x10=8,
            hr_zone_ms=[1000, 2000, 3000, 4000, 0, 0],
            avg_speed_mmps=1500,
            max_speed_mmps=5000,
            total_ascent_m=20,
            total_descent_m=18,
            avg_alt_raw=2550,
            max_alt_raw=2600,
            min_alt_raw=2500,
        )
        with FitStore(self.db_path) as store:
            res = store.ingest_bytes(
                source_key="local:ext.fit",
                source="local",
                remote_id=None,
                filename="ext.fit",
                data=fit_data,
            )
            self.assertEqual(res.status, "ok")
            row = store.db.execute(
                "SELECT hr_zone_ms_json, anaerobic_te, avg_speed_mps, max_speed_mps, "
                "total_ascent_m, total_descent_m, avg_alt_m, max_alt_m, min_alt_m "
                "FROM sessions WHERE session_id = ?",
                (res.canonical_session_id,),
            ).fetchone()
            self.assertEqual(row[0], "[1000, 2000, 3000, 4000, 0, 0]")
            self.assertEqual(row[1], 0.8)
            self.assertEqual(row[2], 1.5)
            self.assertEqual(row[3], 5.0)
            self.assertEqual(row[4], 20)
            self.assertEqual(row[5], 18)
            self.assertEqual(row[6], 10.0)
            self.assertEqual(row[7], 20.0)
            self.assertEqual(row[8], 0.0)


if __name__ == "__main__":
    unittest.main()
