import datetime as dt
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Backend"))
import renewal as engine

from signing_fixture import SigningTargetTestCase

class ArchiveTests(unittest.TestCase):
    def test_unsafe_archive_members(self):
        for name, mode in (("Payload/../../elsewhere", stat.S_IFREG), ("Payload/link", stat.S_IFLNK),
                           ("/Payload/App.app", stat.S_IFREG), ("Payload/a\\b", stat.S_IFREG)):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as root:
                source = Path(root) / "input.ipa"
                member = zipfile.ZipInfo(name)
                member.external_attr = (mode | 0o777) << 16
                with zipfile.ZipFile(source, "w") as archive:
                    archive.writestr(member, "elsewhere")
                with self.assertRaises(engine.RenewalError):
                    engine.extract(source, Path(root) / "unpacked")

    def test_extension_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            source = Path(root) / "input.ipa"
            with zipfile.ZipFile(source, "w") as archive:
                archive.writestr("Payload/App.app/PlugIns/Example.appex/Info.plist", "")
            with self.assertRaisesRegex(engine.RenewalError, "扩展"):
                engine.extract(source, Path(root) / "unpacked")


class RenewalTests(SigningTargetTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)
        self.folder = self.data / "apps" / engine.ATLAS
        self.folder.mkdir(parents=True)
        self.expiry = dt.datetime.now(engine.UTC) + dt.timedelta(days=6)
        self.record = dict(id=engine.ATLAS, team=engine.TEAM, device=engine.DEVICE,
                           version="1.0", build="1", expires=self.expiry.isoformat())
        engine.write_record(self.folder, self.record)
        self.phone = dict(version="1.0", bundleVersion="1", builtByDeveloper=True)
        self.profile = dict(ExpirationDate=self.expiry.replace(tzinfo=None),
                            CreationDate=(self.expiry-dt.timedelta(days=7)).replace(tzinfo=None), UUID="example")

    def update(self, manual=True):
        return engine.renew(self.data, engine.ATLAS, manual)

    def test_healthy_schedule_is_local(self):
        with patch.object(engine, "installed", side_effect=AssertionError("unnecessary device probe")):
            self.assertEqual(self.update(False)["status"], "current")

    def test_manual_contacts_xcode_but_does_not_reinstall_same_profile(self):
        with patch.object(engine, "installed", return_value=self.phone), \
                patch.object(engine, "new_profile", return_value=(None, self.profile)) as build, \
                patch.object(engine, "prepare_app", side_effect=AssertionError("redundant install")):
            self.assertEqual(self.update()["status"], "current")
            build.assert_called_once()

    def test_offline_and_uninstalled(self):
        with patch.object(engine, "installed", side_effect=engine.DeviceOffline("offline")):
            self.assertEqual(self.update()["status"], "offline")
        with patch.object(engine, "installed", return_value=None):
            self.assertEqual(self.update()["status"], "absent")

    def test_different_installed_build_is_preserved(self):
        with patch.object(engine, "installed", return_value=dict(self.phone, bundleVersion="2")), \
                patch.object(engine, "new_profile", side_effect=AssertionError("wrong build")):
            self.assertEqual(self.update()["status"], "error")

    def test_failing_install_does_not_advance_expiry(self):
        later = dict(self.profile, ExpirationDate=self.profile["ExpirationDate"]+dt.timedelta(days=1))
        with patch.object(engine, "installed", return_value=self.phone), \
                patch.object(engine, "new_profile", return_value=(None, later)), \
                patch.object(engine, "prepare_app", return_value="app"), \
                patch.object(engine, "command", side_effect=engine.RenewalError("install failed")):
            self.assertEqual(self.update()["status"], "error")
            self.assertEqual(engine.list_apps(self.data)[0], self.record)

    def test_fresh_expiry_committed_after_verification(self):
        later = dict(self.profile, ExpirationDate=self.profile["ExpirationDate"]+dt.timedelta(days=1))
        with patch.object(engine, "installed", return_value=self.phone) as lookup, \
                patch.object(engine, "new_profile", return_value=(None, later)), \
                patch.object(engine, "prepare_app", return_value="app"), \
                patch.object(engine, "command", return_value=b"{}"):
            self.assertEqual(self.update()["status"], "renewed")
            self.assertEqual(lookup.call_count, 3)
            self.assertEqual(engine.list_apps(self.data)[0]["expires"], engine.timestamp(later["ExpirationDate"]))


class PinUpdates(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.old = {"version": "1.0", "build": "1", "sha256": "a" * 64}
        self.new = {"version": "1.1", "build": "2", "sha256": "b" * 64}
        self.target = self.root / "apps" / engine.ATLAS
        self.target.mkdir(parents=True)
        self.entry = self.root / "staging"
        self.entry.mkdir()
        (self.target / "Original.ipa").write_bytes(b"old")
        (self.entry / "Original.ipa").write_bytes(b"new")
        engine.write_record(self.target, self.old)

    def test_new_pin_replaces_old_only_after_metadata_commits(self):
        engine.commit_import(self.entry, self.target, self.new)
        record = engine.list_apps(self.root)[0]
        self.assertEqual(record["build"], "2")
        self.assertEqual(engine.archive_path(self.target, record).read_bytes(), b"new")
        self.assertFalse((self.target / "Original.ipa").exists())

    def test_failed_commit_leaves_original_and_record_intact(self):
        with patch.object(engine, "write_record", side_effect=OSError("disk full")), self.assertRaises(OSError):
            engine.commit_import(self.entry, self.target, self.new)
        self.assertEqual(engine.list_apps(self.root)[0], self.old)
        self.assertEqual(engine.archive_path(self.target, self.old).read_bytes(), b"old")
        self.assertFalse((self.target / ("b" * 64 + ".ipa")).exists())

    def test_duplicate_pin_skipped_and_same_build_cannot_be_replaced(self):
        for incoming in [self.old.copy(), dict(self.old, sha256="b" * 64)]:
            with self.assertRaises(engine.RenewalError):
                engine.commit_import(self.entry, self.target, incoming)
            self.assertEqual(engine.list_apps(self.root)[0], self.old)


if __name__ == "__main__":
    unittest.main()
