import datetime as dt
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Backend"))
import ipa_install as installer
import renewal as r

from signing_fixture import SigningTargetTestCase

class InstallTests(SigningTargetTestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.data = Path(root.name)
        self.ipa = self.data / "Input.ipa"
        self.ipa.write_bytes(b"released ipa")
        self.info = dict(source_id="example.app", name="Example", version="2.0", build="10", signature="未签名",
                         source_team=None, extensions=0)
        self.phone = None
        self.download_url = "file:///installed/new/App.app"
        self.inspect = self.mock(installer.package_signing, "inspect_archive", return_value=self.info)
        self.device = self.mock(installer, "_device_state", side_effect=lambda _: ("iPhone", self.phone))
        self.ownership = self.mock(installer, "_owned", side_effect=lambda target, app, *args: app["developer"])
        self.profile = dict(ExpirationDate=dt.datetime.utcnow()+dt.timedelta(days=7),
                            CreationDate=dt.datetime.utcnow(), UUID="new-profile")
        self.prepare = self.mock(installer.package_signing, "prepare", return_value=(Path("App.app"), self.profile))
        self.submit = self.mock(installer, "_install_app", side_effect=self.perform_install)

    def mock(self, obj, name, **kwargs):
        p = patch.object(obj, name, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def phone_app(self, bundle, version="2.0", build="10", url="file:///installed/old/App.app", developer=True):
        return dict(id=bundle, version=version, build=build, url=url, developer=developer)

    def perform_install(self, _, target):
        self.phone = self.phone_app(target, self.info["version"], self.info["build"], self.download_url)
        return self.download_url

    def preview(self):
        return installer.preview(self.data, self.ipa)

    def install(self):
        return installer.install(self.data, self.ipa, self.preview()["token"])

    def legacy(self, bundle, sha="b" * 64):
        folder = self.data / "apps" / bundle
        folder.mkdir(parents=True)
        record = dict(id=bundle, name="Old", version="1", build="1", device=r.DEVICE, team=r.TEAM, sha256=sha)
        r.write_record(folder, record)
        (folder / "Original.ipa").write_bytes(b"old")
        return record

    def test_isolated_install_then_revision_uses_same_source(self):
        preview = self.preview()
        self.assertTrue(preview["can_install"])
        self.assertNotEqual(preview["target_id"], self.info["source_id"])
        record = self.install()
        self.assertEqual(record["source_id"], self.info["source_id"])
        self.assertEqual(record["signing_recipe"], "import-v1")
        self.assertEqual(r.archive_path(self.data / "apps" / record["id"], record).read_bytes(), self.ipa.read_bytes())
        self.assertFalse(installer.pending(self.data, record["id"]))
        self.info.update(build="11")
        self.assertEqual((self.preview()["target_id"], self.preview()["action"]), (record["id"], "update"))

    def test_migrated_app_can_adopt_newer_installed_version(self):
        self.legacy(r.PILI)
        self.info["source_id"] = "com.example.pilinara"
        self.phone = self.phone_app(r.PILI)
        self.assertEqual((self.preview()["target_id"], self.preview()["action"]), (r.PILI, "reinstall"))
        record = self.install()
        self.assertEqual(record["id"], r.PILI)
        self.assertFalse((self.data / "apps" / r.PILI / "Original.ipa").exists())

    def test_refuses_store_or_unmanaged_collision_and_downgrade(self):
        target = self.preview()["target_id"]
        self.phone = self.phone_app(target)
        self.assertFalse(self.preview()["can_install"])
        self.info.update(source_id=r.ATLAS, source_team=r.TEAM)
        self.legacy(r.ATLAS)
        self.phone = self.phone_app(r.ATLAS, developer=False)
        self.assertFalse(self.preview()["can_install"])
        self.phone = self.phone_app(r.ATLAS, version="10.0")
        self.assertIn("降级", self.preview()["reason"])
        self.submit.assert_not_called()

    def test_verified_same_team_unmanaged_app_can_be_adopted_after_confirmation(self):
        self.info.update(source_team=r.TEAM)
        self.phone = self.phone_app(self.info["source_id"])
        preview = self.preview()
        self.assertEqual(preview["action"], "reinstall")
        self.assertIn("团队签名", preview["reason"])
        record = installer.install(self.data, self.ipa, preview["token"])
        self.assertEqual(record["id"], self.info["source_id"])

    def test_previews_offline_without_mutation(self):
        self.device.side_effect = r.DeviceOffline("设备离线")
        preview = self.preview()
        self.assertFalse(preview["can_install"])
        self.assertEqual(preview["name"], "Example")
        self.assertEqual(preview["action"], "blocked")
        self.assertFalse((self.data / "apps").exists())

    def test_changed_source_or_device_needs_fresh_preview(self):
        token = self.preview()["token"]
        self.ipa.write_bytes(b"changed")
        with self.assertRaisesRegex(r.RenewalError, "重新预览"):
            installer.install(self.data, self.ipa, token)
        fresh = self.preview()
        self.phone = self.phone_app(fresh["target_id"])
        with self.assertRaises(r.RenewalError):
            installer.install(self.data, self.ipa, fresh["token"])
        self.submit.assert_not_called()

    def test_device_change_while_signing_stops_install(self):
        def intervene(*args):
            target = self.preview()["target_id"]
            self.phone = self.phone_app(target)
            return Path("app"), self.profile
        self.prepare.side_effect = intervene
        with self.assertRaisesRegex(r.RenewalError, "签名期间"):
            self.install()
        self.submit.assert_not_called()

    def test_same_version_without_receipt_or_new_container_is_not_verified(self):
        old = self.legacy(r.ATLAS)
        self.info.update(source_id=r.ATLAS, source_team=r.TEAM)
        self.phone = self.phone_app(r.ATLAS)
        self.submit.side_effect = None
        self.submit.return_value = ""
        with self.assertRaisesRegex(r.RenewalError, "尚未核实"):
            self.install()
        self.assertEqual(r.list_apps(self.data), [old])
        self.assertEqual(installer.recover(self.data), [])
        self.assertTrue(installer.pending(self.data, r.ATLAS))
        # Same-build retry explicitly invokes the installer again, then its matching receipt permits commit.
        self.submit.side_effect = self.perform_install
        self.assertEqual(self.install()["build"], "10")
        self.assertFalse(installer.pending(self.data, r.ATLAS))

    def test_new_record_persist_failure_recovers_without_reinstall_or_source_path(self):
        target = self.preview()["target_id"]
        with patch.object(r, "write_record", side_effect=OSError("disk full")), self.assertRaisesRegex(r.RenewalError, "记录尚待写入"):
            self.install()
        self.ipa.unlink()
        self.assertTrue(installer.pending(self.data, target))
        self.assertEqual(r.list_apps(self.data), [])
        self.device.side_effect = AssertionError("already verified")
        finished = installer.recover(self.data)
        self.assertEqual([item["id"] for item in finished], [target])
        self.assertEqual(r.list_apps(self.data), finished)
        self.submit.assert_called_once()

    def test_rejected_install_preserves_prior_record_and_releases_staged_ipa(self):
        old = self.legacy(r.ATLAS)
        self.info.update(source_id=r.ATLAS, source_team=r.TEAM)
        self.phone = self.phone_app(r.ATLAS)
        self.submit.side_effect = r.RenewalError("device is locked")
        with self.assertRaisesRegex(r.RenewalError, "解锁"):
            self.install()
        self.assertEqual(r.list_apps(self.data), [old])
        self.assertFalse(installer.pending(self.data, r.ATLAS))
        folder = self.data / "apps" / r.ATLAS
        self.assertEqual([i.name for i in folder.glob("*.ipa")], ["Original.ipa"])

    def test_untrusted_different_team_does_not_occupy_managed_bundle(self):
        self.legacy(r.ATLAS)
        self.info.update(source_id=r.ATLAS, source_team="OTHERTEAM")
        self.assertNotEqual(self.preview()["target_id"], r.ATLAS)

    def test_team_evidence_required_to_adopt_already_installed_app(self):
        self.info.update(source_team=r.TEAM)
        self.phone = self.phone_app(self.info["source_id"])
        self.ownership.side_effect = None
        self.ownership.return_value = False
        self.assertFalse(self.preview()["can_install"])

    def test_corrupt_transaction_is_isolated(self):
        invalid = self.data / "InstallTransactions" / "bad.record.json"
        invalid.parent.mkdir(parents=True)
        invalid.write_text("{")
        self.assertEqual(installer.recover(self.data), [])
        self.assertEqual(self.install()["name"], self.info["name"])


if __name__ == "__main__":
    unittest.main()
