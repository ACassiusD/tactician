from contextlib import closing
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts.sync_tft_academy_windows import create_snapshot, default_source, sync


class WindowsTFTAcademySyncTests(unittest.TestCase):
    def test_snapshot_includes_committed_wal_without_checkpoint_or_sidecar_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "tft-events.db"
            snapshot = Path(tmp) / "snapshot.db"
            connection = sqlite3.connect(source)
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA wal_autocheckpoint=0")
            connection.execute("CREATE TABLE events (id INTEGER, data TEXT)")
            connection.execute("INSERT INTO events VALUES (1, 'private-event')")
            connection.commit()
            self.assertTrue(source.with_name(source.name + "-wal").exists())

            digest = create_snapshot(source, snapshot)

            self.assertEqual(len(digest), 64)
            with closing(sqlite3.connect(snapshot)) as copied, copied:
                self.assertEqual(copied.execute("SELECT * FROM events").fetchone(), (1, "private-event"))
                self.assertEqual(copied.execute("PRAGMA quick_check").fetchone()[0], "ok")
            connection.close()

    def test_default_source_uses_roaming_profile_without_username(self):
        path = default_source({"APPDATA": r"D:\Profiles\owner\Roaming"})
        self.assertEqual(path.name, "tft-events.db")
        self.assertEqual(path.parent.name, "TFTAcademy")

    def test_successful_digest_skips_unchanged_transfer(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.db"
            state = Path(tmp) / "state.json"
            with closing(sqlite3.connect(source)) as db, db:
                db.execute("CREATE TABLE games (id INTEGER)")
            calls = []

            def runner(*args, **kwargs):
                calls.append(args)
                return subprocess.CompletedProcess(args[0], 0, b"ok", b"")

            self.assertEqual(sync(source, state, "private-host", runner=runner), "synchronized")
            self.assertEqual(sync(source, state, "private-host", runner=runner), "no-change")
            self.assertEqual(len(calls), 1)

    def test_transfer_failure_retries_and_does_not_advance_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.db"
            state = Path(tmp) / "state.json"
            with closing(sqlite3.connect(source)) as db, db:
                db.execute("CREATE TABLE games (id INTEGER)")
            calls = []

            def runner(*args, **kwargs):
                calls.append(args)
                return subprocess.CompletedProcess(args[0], 255, b"", b"sensitive remote details")

            with self.assertRaisesRegex(RuntimeError, "failed after 3 attempts"):
                sync(source, state, "owner@private-host", retries=3, runner=runner)
            self.assertEqual(len(calls), 3)
            self.assertFalse(state.exists())

    def test_logs_do_not_disclose_paths_target_or_database_contents(self):
        with tempfile.TemporaryDirectory(prefix="SecretOwner-") as tmp:
            source = Path(tmp) / "private.db"
            state = Path(tmp) / "state.json"
            with closing(sqlite3.connect(source)) as db, db:
                db.execute("CREATE TABLE secrets (value TEXT)")
                db.execute("INSERT INTO secrets VALUES ('private-puuid')")
            messages = []
            result = sync(
                source, state, "owner@private-host", dry_run=True,
                output=messages.append,
            )
            rendered = "\n".join(messages)
            self.assertEqual(result, "pending")
            for secret in (tmp, "private.db", "private-puuid", "owner@private-host"):
                self.assertNotIn(secret, rendered)


if __name__ == "__main__":
    unittest.main()
