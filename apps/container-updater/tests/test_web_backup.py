"""Focused DCC Web data-backup tests using synthetic SQLite and file metadata."""
import base64
import hashlib
import io
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from updater import DCC_WEB_BACKUP_ERROR, DCC_WEB_BACKUP_SPACE, UpdateService


class WebBackupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.volume = {"Type": "volume", "Name": "web-data", "Destination": "/data",
                       "Source": "/volumes/web-data", "RW": True}
        self.web = SimpleNamespace(id="qa-web", attrs={
            "Mounts": [self.volume], "Config": {"Image": "ghcr.io/hattimon/dcc-web:0.3.8"},
            "State": {"Status": "exited"}, "Image": "sha256:old"},
            reload=Mock(), exec_run=Mock(), get_archive=Mock())
        self.client = SimpleNamespace(
            volumes=SimpleNamespace(get=Mock(return_value=SimpleNamespace(
                attrs={"Driver": "local", "Scope": "local", "Options": None}))),
            containers=SimpleNamespace(list=Mock(return_value=[self.web]), create=Mock()))
        self.service = UpdateService(self.client, backup_directory=self.root / "backups")

    @staticmethod
    def archive(files, extra=None):
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w") as tar:
            directory = tarfile.TarInfo("data")
            directory.type = tarfile.DIRTYPE
            directory.mode = 0o700
            directory.uid = directory.gid = 10001
            tar.addfile(directory)
            for name, data in files.items():
                member = tarfile.TarInfo("data/" + name)
                member.size, member.mode = len(data), 0o600
                member.uid = member.gid = 10001
                tar.addfile(member, io.BytesIO(data))
            if extra:
                tar.addfile(extra)
        return stream.getvalue()

    def make_wal(self):
        database = self.root / "db.sqlite3"
        conn = sqlite3.connect(database)
        self.addCleanup(conn.close)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("CREATE TABLE sample(value TEXT)")
        conn.execute("INSERT INTO sample VALUES ('initial')")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        stale = database.read_bytes()
        conn.execute("INSERT INTO sample VALUES ('committed-in-wal')")
        conn.commit()
        snapshot = self.root / "online.sqlite3"
        with closing(sqlite3.connect(snapshot)) as copy:
            conn.backup(copy)
        return database, stale, snapshot

    def assert_backup(self, backup):
        with tarfile.open(backup, "r:") as tar:
            self.assertNotIn("data/dcc-web.sqlite3-wal", tar.getnames())
            self.assertNotIn("data/dcc-web.sqlite3-shm", tar.getnames())
            member = tar.getmember("data/dcc-web.sqlite3")
            self.assertEqual((member.uid, member.gid, member.mode), (10001, 10001, 0o600))
            self.assertEqual(tar.extractfile("data/master-key").read(), b"synthetic-key")
            target = self.root / "verified.sqlite3"
            target.write_bytes(tar.extractfile(member).read())
        with closing(sqlite3.connect(target)) as db:
            self.assertEqual(db.execute("SELECT value FROM sample ORDER BY rowid").fetchall(),
                             [("initial",), ("committed-in-wal",)])
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])

    def test_online_backup_does_not_accept_a_structurally_valid_but_stale_hot_copy(self):
        _, stale, snapshot = self.make_wal()
        payload = self.archive({"dcc-web.sqlite3": stale, "master-key": b"synthetic-key"})
        self.web.get_archive.return_value = ([payload], {})
        self.web.exec_run.return_value = SimpleNamespace(exit_code=0, output=base64.b64encode(snapshot.read_bytes()))
        backup = self.service._backup_panel_data(self.web, web_snapshot="online")
        self.assert_backup(backup)
        self.assertEqual(self.web.exec_run.call_args.kwargs["user"], "10001:10001")

    def test_live_snapshot_reads_wal_and_does_not_create_a_missing_database(self):
        def execute(command, **kwargs):
            process = subprocess.run([sys.executable, *command[1:]], capture_output=True, check=False)
            return SimpleNamespace(exit_code=process.returncode, output=process.stdout)

        self.web.exec_run.side_effect = execute
        database, _, _ = self.make_wal()
        destination = self.root / "source-copy.sqlite"
        self.assertTrue(self.service._online_sqlite_snapshot(self.web, database.as_posix(), destination))
        with closing(sqlite3.connect(destination)) as copy:
            self.assertEqual(copy.execute("SELECT value FROM sample ORDER BY rowid").fetchall(),
                             [("initial",), ("committed-in-wal",)])

        missing = self.root / "missing.sqlite3"
        self.assertFalse(self.service._online_sqlite_snapshot(self.web, missing.as_posix(), destination))
        self.assertFalse(missing.exists())

    def test_quiesced_backup_normalizes_uncheckpointed_wal(self):
        database, _, _ = self.make_wal()
        payload = self.archive({"dcc-web.sqlite3": database.read_bytes(),
                                "dcc-web.sqlite3-wal": Path(str(database) + "-wal").read_bytes(),
                                "master-key": b"synthetic-key"})
        self.web.get_archive.return_value = ([payload], {})
        backup = self.service._backup_panel_data(self.web, web_snapshot="offline")
        self.assert_backup(backup)
        self.web.exec_run.assert_not_called()

    def test_failed_live_backup_is_not_replaced_with_an_unverified_hot_copy(self):
        _, stale, _ = self.make_wal()
        self.web.get_archive.return_value = ([self.archive({"dcc-web.sqlite3": stale,
                                                           "master-key": b"synthetic-key"})], {})
        self.web.exec_run.return_value = SimpleNamespace(exit_code=1, output=b"")
        with self.assertRaises(RuntimeError):
            self.service._backup_panel_data(self.web, web_snapshot="online")
        self.assertEqual(list(self.service.backup_directory.glob("*.tar")), [])

    def test_missing_database_key_and_unsafe_archive_members_are_rejected(self):
        _, stale, _ = self.make_wal()
        files = {"dcc-web.sqlite3": stale, "master-key": b"synthetic-key"}
        symlink = tarfile.TarInfo("data/symlink")
        symlink.type, symlink.linkname = tarfile.SYMTYPE, "/etc"
        for payload in (self.archive({"master-key": b"x"}), self.archive({"dcc-web.sqlite3": stale}),
                        self.archive(files, symlink), self.archive({**files, "../outside": b"x"}),
                        self.archive({**files, "dcc-web.sqlite3": b"not a database" * 10})):
            with self.subTest(payload_size=len(payload)):
                self.web.get_archive.return_value = ([payload], {})
                with self.assertRaises(RuntimeError):
                    self.service._backup_panel_data(self.web, web_snapshot="offline")
        self.assertEqual(list(self.service.backup_directory.glob("*.tar")), [])

    def test_insufficient_space_aborts_without_archive_read(self):
        with patch("updater.shutil.disk_usage", return_value=SimpleNamespace(free=0)):
            with self.assertRaisesRegex(RuntimeError, DCC_WEB_BACKUP_SPACE):
                self.service._backup_panel_data(self.web, web_snapshot="online")
        self.web.get_archive.assert_not_called()

    def test_restore_scope_rejects_shared_nested_or_nonlocal_mounts(self):
        self.assertEqual(self.service._web_data_volume(self.web, [self.web]), "web-data")
        peer = SimpleNamespace(id="other", attrs={"Mounts": [dict(self.volume)]})
        with self.assertRaisesRegex(RuntimeError, DCC_WEB_BACKUP_ERROR):
            self.service._web_data_volume(self.web, [self.web, peer])
        self.web.attrs["Mounts"].append({"Destination": "/data/nested", "Type": "bind"})
        with self.assertRaisesRegex(RuntimeError, DCC_WEB_BACKUP_ERROR):
            self.service._web_data_volume(self.web, [self.web])
        self.web.attrs["Mounts"].pop()
        self.client.volumes.get.return_value.attrs["Options"] = {"device": "/outside"}
        with self.assertRaisesRegex(RuntimeError, DCC_WEB_BACKUP_ERROR):
            self.service._web_data_volume(self.web, [self.web])

    def test_corrupted_backup_cannot_create_restore_helper(self):
        archive = self.root / "backup.tar"
        archive.write_bytes(b"synthetic")
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        archive.write_bytes(b"modified")
        with self.assertRaises(RuntimeError):
            self.service._restore_web_data(self.web, "web-data", archive, digest)
        self.client.containers.create.assert_not_called()


if __name__ == "__main__":
    unittest.main()
